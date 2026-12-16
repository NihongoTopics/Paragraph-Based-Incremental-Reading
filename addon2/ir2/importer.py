# -*- coding: utf-8 -*-
"""取り込みダイアログ（PBIR → Import ...）と PBIR → Check Duplicates。"""

import functools
import json
import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urlparse, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from aqt import mw
from aqt.operations import QueryOp
from aqt.qt import (
    QBuffer, QByteArray, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QImage, QImageIOHandler,
    QImageReader, QIODevice, QLabel, QLineEdit, QMenu, QPushButton, QSizePolicy, QTimer, QUrl, QWebEnginePage,
    QWebEngineScript, QWebEngineSettings, QWebEngineView, QWidget, Qt,
)
from aqt.theme import theme_manager
from aqt.utils import showText, showWarning, tooltip

from . import core
from .widgets import fill_deck_menu, menu_text


def _button(text: str, on_click=None) -> QPushButton:
    """ダイアログのボタン。Return で押されないように既定のボタンにしない。"""
    b = QPushButton(text)
    b.setAutoDefault(False)
    if on_click:
        b.clicked.connect(on_click)
    return b


class _WrapLabel(QLabel):
    """折り返す文字の欄。中身の長さでダイアログの幅を広げない。

    Qt の折り返しは空白などでしか切れないので、長い URL やファイル名がそのまま欄の最小の幅になり、左半分が
    広がってプレビューを押しつぶしていた。そこで横の大きさは中身から決めず（Ignored）、URL やパスの区切り
    （/ ? & = など）のあとに幅の無い空白（U+200B）を入れてそこで切れるようにする。それでも収まらない部分は欄で切れる。
    文書の題名などをそのまま出すので、HTML としては読まない（PlainText）。
    """

    _BREAK_AFTER = re.compile(r"([/?&=#_.,:;-])(?=\S)")

    def __init__(self, text: str = ""):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        policy = self.sizePolicy()  # setWordWrap が付けた heightForWidth を残す
        policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
        self.setSizePolicy(policy)
        self.setText(text)

    def setText(self, text: str) -> None:
        super().setText(self._BREAK_AFTER.sub("\\1\u200b", text))


def _warning_label() -> QLabel:
    """取り込みダイアログの重複の警告。_show_lines で出す。"""
    label = _WrapLabel()
    label.hide()
    return label


def _show_lines(label: QLabel, lines: list) -> None:
    """lines があれば 1 行ずつ出し、無ければ隠す。"""
    label.setText("\n".join(lines))
    label.setVisible(bool(lines))


# ---------------------------------------------------------------- 取り込みダイアログ

class _PreviewPage(QWebEnginePage):
    """プレビューの中のリンクを押しても、ページを移動しない。"""

    def acceptNavigationRequest(self, url, nav_type, is_main_frame) -> bool:
        return nav_type != QWebEnginePage.NavigationType.NavigationTypeLinkClicked


_last_dir = os.path.expanduser("~")  # ファイル選択で最後に開いたフォルダ（Anki を閉じるまで）


def _looks_like_url(text: str) -> bool:
    u = urlparse(text)
    return u.scheme.lower() in ("http", "https") and bool(u.netloc)


_BLANK = "<!doctype html><html><body></body></html>"


# 取り込みの JS を動かす世界。ページのスクリプトとは別の世界なので、ページから見えず、ページが同じ名前のものを作っても混ざらない
_WORLD = QWebEngineScript.ScriptWorldId.ApplicationWorld


@functools.cache
def _import_script() -> QWebEngineScript:
    """取り込みの JS。Mozilla Readability 0.6.0（vendor/Readability.js、Apache-2.0。Firefox のリーダービューの処理）と、
    同じ版の isProbablyReaderable（vendor/Readability-readerable.js。Firefox がリーダービューのボタンを出すかを決める処理。
    _WebArticle が使う）と、記事を文書の形にする import.js（Pilcrow と同じファイル）。ページに入れておくと、文書を
    読み込むたびに _WORLD で動く。"""
    script = QWebEngineScript()
    script.setSourceCode("\n".join(core.asset(name) for name in (
        "vendor/Readability.js", "vendor/Readability-readerable.js", "import.js")))
    script.setWorldId(_WORLD)
    script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    return script


@functools.cache
def _frames_script() -> QWebEngineScript:
    """画面に出ていないページの、描画の代わり。エンジンは見えないページを描画しないので、ページのスクリプトが次の描画の
    ときにするつもりのこと（requestAnimationFrame）は、いつまでも起きない。React はあとから届いた部分を次の描画で
    見せるので、X の記事の本文は隠れたままになる。そこでタイマーで代える（Pilcrow も同じ: DocumentImport.swift の
    pageWithFrames）。ページのスクリプトが使うものなので、ページと同じ世界（MainWorld）で動かす。"""
    script = QWebEngineScript()
    script.setSourceCode(
        "window.requestAnimationFrame = (callback) => setTimeout(() => callback(performance.now()), 16);"
        "window.cancelAnimationFrame = clearTimeout;")
    script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
    script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    return script


def _run(page: QWebEnginePage, call: str, callback) -> None:
    """import.js の関数の呼び出し call を page の _WORLD で動かし、戻り値（JSON で受け取ったもの）を callback に渡す。
    動かなかったときは None を渡す。"""
    def done(result) -> None:
        try:
            callback(json.loads(result))
        except (TypeError, ValueError):
            callback(None)

    page.runJavaScript(f"JSON.stringify({call})", _WORLD, done)


class _ImportPage:
    """取り込みの JS（_import_script）を動かす、見えない空の QWebEnginePage。

    call(name, args, callback) は import.js の関数 name を args で呼び、戻り値を callback に渡す（_run）。
    """

    def __init__(self, parent):
        self.page = QWebEnginePage(parent)
        self.page.scripts().insert(_import_script())
        self._ready = False
        self._queue = []
        self.page.loadFinished.connect(self._set_ready)
        self.page.setHtml(_BLANK)

    def _set_ready(self, _ok: bool) -> None:
        self._ready = True
        queue, self._queue = self._queue, []
        for args in queue:
            self.call(*args)

    def call(self, name: str, args: list, callback) -> None:
        if self._ready:
            _run(self.page, f"{name}(...{json.dumps(args)})", callback)
        else:
            self._queue.append((name, args, callback))


class _WebArticle(QWebEnginePage):
    """URL の HTML のページを、ブラウザが出すとおりに（ページのスクリプトを動かして）読み込み、その記事を import.js の
    irImport で取り出して callback に渡す、見えないページ。

    スクリプトが記事を描くページ（Scrapbox など）では、サーバーが送る HTML に記事が無い（Scrapbox の本文は検索エンジン
    向けの隠れた要約にしか無く、Readability はそれを飛ばす）。そこで読み込みが済んだらすぐと、そのあと 0.5 秒ごとに
    10 秒まで、Readability が記事を見つけるまで試す（Safari のリーダーが、ページが記事を描いてから出るのと同じ。
    Pilcrow も同じ: DocumentImport.swift の prepare）。

    ページは setHtml でなく、エンジン自身に URL から読み込ませる（ImportDialog は fetch_url で読んだものから、HTML か平文かと、
    読めないときの理由を知る）。setHtml は内容を % 表記の data: URL にして読み込むので、それが 2 MB を超えると読み込まない。
    日本語は 1 文字が 9 バイトになり、ja.wikipedia.org/wiki/日本 の 2.2 MB の HTML は 3.9 MB になる（Anki 26.09.2 の
    Qt WebEngine で確かめた）。画像は読み込まない。Readability は img の属性を読むだけで、取り込む画像は accept が
    ダウンロードする。画像を待たないので、ja.wikipedia.org/wiki/猫 の読み込みは 10 秒から 2 秒になる。

    ただし、記事の周り（メニュー、「読み込み中」の表示、題名）を先に描き、記事をあとから描くページ（X の記事など）では、
    Readability はその周りを記事として返す。エラーにならないので、記事が描かれる前に取り込みが済んでしまう。そこで、
    サーバーが送った HTML に記事が無いページでは（drawn。ImportDialog._prepare が確かめる）、描画の代わり
    （_frames_script）を入れ、Readability が記事を見つけ、しかも isProbablyReaderable（Firefox がリーダービューのボタンを
    出す条件）が真になるまで待つ。10 秒までにそうならなければ、エラーの無かった最後の結果を使う。
    isProbablyReaderable は、そのままだと隠れた要素の中の文字も数える（要素自身の hidden しか見ない）ので、
    checkVisibility を渡して、見えている文字だけを数える。

    サーバーが送った HTML に記事があるページは、最初に見つけた記事を使う。短いページや、段落の短い日本語のページは、
    記事があっても isProbablyReaderable が偽になるので、いつも待つと 10 秒遅れる。描画の代わりも、いつも入れると記事に
    余計なものが混ざることがある（Pilcrow では、Wikipedia の動画の「Duration: 1 second.」がカードになった）。

    stop() で止める（callback はもう呼ばない）。記事を渡したときも止まる。
    """

    INTERVAL_MS = 500
    TIMEOUT_MS = 10000

    def __init__(self, parent, url: str, drawn: bool, callback):
        super().__init__(parent)
        self.scripts().insert(_import_script())
        if drawn:
            self.scripts().insert(_frames_script())
        self.settings().setAttribute(QWebEngineSettings.WebAttribute.AutoLoadImages, False)
        self.setAudioMuted(True)
        self._callback = callback
        self._stopped = False
        self._drawn = drawn  # ページのスクリプトが記事を描くか（クラスの説明）
        self._good = None    # エラーの無かった最後の記事
        self._left = self.TIMEOUT_MS // self.INTERVAL_MS
        self._retry = QTimer(self)
        self._retry.setSingleShot(True)
        self._retry.setInterval(self.INTERVAL_MS)
        self._retry.timeout.connect(self._try)
        self.loadFinished.connect(self._loaded)
        self.load(QUrl(ascii_url(url)))

    def _loaded(self, ok: bool) -> None:
        self.loadFinished.disconnect(self._loaded)
        if ok:
            self._try()
        else:
            self._finish({"error": "the page did not load"})

    def _try(self) -> None:
        # 相対のリンクは、ページが今いるアドレス（転送やスクリプトが替えたあと）から読む
        _run(self, "{article: irImport(document.documentElement.outerHTML, 'html', location.href), "
                   "readerable: isProbablyReaderable(document, (node) => node.checkVisibility())}", self._tried)

    def _tried(self, result) -> None:
        if self._stopped:
            return
        article = result and result.get("article")
        if not article:
            self._finish(None)  # スクリプトが動かなかった
        elif not article.get("error") and (not self._drawn or result.get("readerable")):
            self._finish(article)
        else:
            if not article.get("error"):
                self._good = article
            if self._left:
                self._left -= 1
                self._retry.start()
            else:
                self._finish(self._good or article)

    def _finish(self, result) -> None:
        callback = self._callback
        self.stop()
        callback(result)

    def stop(self) -> None:
        if not self._stopped:
            self._stopped = True
            self.deleteLater()


class _Article:
    """取り込みダイアログの、取り込む文書の元（URL かファイル）1 個の状態。"""

    def __init__(self):
        self.seq = 0
        self.page = None
        self.reset(None)

    def reset(self, origin) -> None:
        """元を替える（None なら元が無い）。seq を増やして、前の元の取り出しの結果を捨て（ImportDialog._prepare）、
        読み込み中のページを止める。"""
        self.seq += 1
        if self.page is not None:
            self.page.stop()
        self.page = None       # 記事を読むために読み込んでいる web のページ（_WebArticle）
        self.origin = origin   # 説明に出す名前（読み込みが済んだ URL かファイル名）
        self.prepared = None   # 取り込む文書（import.js の irImport の結果: html, paragraphs, images）
        self.error = None      # 文書を作れなかった理由


class ImportDialog(QDialog):
    """取り込みダイアログ。左半分が入力欄、右半分がプレビュー。

    貼り付けの欄があったころと同じ規則で、貼り付けの代わりにファイルを使う。
      - URL 欄は常に文書の Source になる。
      - URL を入れる（貼り付ける）と、すぐに裏で読み込む。読み込めたらプレビューに出す。
      - URL のページも HTML のファイルも、Readability で記事の本文を取り出して出す。URL のページは、ブラウザが出すとおりに
        スクリプトを動かしてから読む（_WebArticle）。平文（Markdown も）はそのまま。どちらも import.js が文書の形にする
        （_ImportPage、_prepare）。
      - ファイルを選ぶと、プレビューはファイルに替わる。取り込むのはファイルで、URL から
        読み込んだ文書は使わない（URL は Source としてだけ使う）。
      - ファイルを外すと（Remove）、URL から読み込んだ文書がプレビューに戻る。
    プレビューは取り込まれる文書全体（import.js の irImport の結果）。
    OK で取り込むのはプレビューに出ている文書で、出ていなければ OK は灰色。文書の画像は media のファイルにする
    （web の画像はダウンロードしてから。accept、core.store_images、import.js の irPlaceImages）。
    Deck はボタンで、PBIR → Move Document と同じデッキのメニューから選ぶ。初期値は選択中のデッキ。
    URL が取り込み済みの文書の Source と同じなら、URL 欄の下に警告を出す。ファイルの段落が取り込み済みの文書の原本にも
    あれば、File の行の下に警告を出す（どちらも取り込みは止めない）。
    """

    FETCH_DELAY_MS = 400  # 打ち込んでいる途中で読み込みに行かないよう、入力が止まるのを待つ

    def __init__(self):
        super().__init__(mw)
        self.setWindowTitle("PBIR: Import Article")
        self._from_url = _Article()    # URL 欄の URL から読み込んだ文書（origin は読み込みが済んだ URL）
        self._from_file = _Article()   # 選んだファイル（origin はファイル名）
        self._url_error = None     # 読み込めなかった理由（今の URL のもの）
        self._fetching = None      # 読み込み中の URL
        self._shown = None         # プレビューに出している文書（_Article.prepared）
        self._ready = None         # OK で取り込む文書（プレビューに出ていて段落があるもの）
        self._closed = False
        self._preview_path = None
        root = QHBoxLayout(self)

        left = QWidget()
        form = QFormLayout(left)
        # macOS の既定（FieldsStayAtSizeHint）では URL 欄が狭いままになる。欄を左半分の幅いっぱいに広げる
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.url = QLineEdit()
        self.url.setPlaceholderText("https://...")
        self.url.textChanged.connect(self._url_changed)
        self.url.returnPressed.connect(self._fetch_now)
        form.addRow("URL", self.url)
        # URL 欄の URL が、取り込み済みの文書の Source と同じなら、ここに出す（_check_url_dupes）
        self.url_dupes = _warning_label()
        form.addRow("", self.url_dupes)
        self._page = _ImportPage(self)
        self._fetch_timer = QTimer(self)
        self._fetch_timer.setSingleShot(True)
        self._fetch_timer.timeout.connect(self._fetch_now)
        self.file_label = _WrapLabel("No file chosen")
        choose = _button("Choose File ...", self.choose_file)
        # ファイルを外すため。ファイルを選んでいるときだけ出す
        self.remove_file = _button("Remove", self.clear_file)
        self.remove_file.hide()
        file_row = QWidget()
        row = QHBoxLayout(file_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.file_label, 1)
        row.addWidget(self.remove_file)
        row.addWidget(choose)
        form.addRow("File", file_row)
        # ファイルの段落が、取り込み済みの文書の原本にもあれば、ここに出す（_check_file_dupes）
        self.file_dupes = _warning_label()
        form.addRow("", self.file_dupes)
        # 取り込み先のデッキ。PBIR → Move Document と同じメニュー（fill_deck_menu）から選ぶ
        current = mw.col.decks.current()
        self._deck_id, self._deck_name = current["id"], current["name"]
        self.deck = _button(menu_text(self._deck_name))
        # 欄を広げる設定（AllNonFixedFieldsGrow）でも、デッキのボタンは名前の幅のまま
        self.deck.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        deck_menu = QMenu(self.deck)
        deck_menu.aboutToShow.connect(
            lambda: fill_deck_menu(deck_menu, {self._deck_id}, self._pick_deck))
        self.deck.setMenu(deck_menu)
        form.addRow("Deck", self.deck)
        self.summary = _WrapLabel()
        form.addRow(self.summary)
        bb = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        self.ok = bb.button(QDialogButtonBox.StandardButton.Ok)
        # Return は URL 欄での読み込みに使う。OK を既定のボタンにしない
        for b in bb.buttons():
            b.setAutoDefault(False)
            b.setDefault(False)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

        self.preview = QWebEngineView()
        self.preview.setPage(_PreviewPage(self.preview))
        # ファイルのドロップを受けない。受けると、QWebEngineView は落としたファイルをプレビューに開く
        self.preview.setAcceptDrops(False)
        # 記事の HTML を出すだけなので JS は動かさない（取り込みで script は落とすが、
        # onerror などの属性は残る）
        self.preview.settings().setAttribute(
            QWebEngineSettings.WebAttribute.JavascriptEnabled, False)
        root.addWidget(left, 1)
        root.addWidget(self.preview, 1)
        self.resize(1200, 760)
        self._refresh()

    # ------------------------------------------------ URL

    def _url_changed(self, text: str) -> None:
        """URL 欄が変わった。前の URL の文書は捨て、入力が止まったら読み込む。"""
        self._from_url.reset(None)
        self._url_error = self._fetching = None
        self.url_dupes.hide()
        if _looks_like_url(text.strip()):
            self._fetch_timer.start(self.FETCH_DELAY_MS)
        else:
            self._fetch_timer.stop()
        self._refresh()

    def _fetch_now(self) -> None:
        self._fetch_timer.stop()
        url = self.url.text().strip()
        if not _looks_like_url(url) or url in (self._fetching, self._from_url.origin):
            return
        self._check_url_dupes(url)
        seq = self._from_url.seq
        self._fetching = url

        def task() -> tuple:
            return fetch_url(url)

        def on_done(fut) -> None:
            if self._closed or seq != self._from_url.seq:
                return  # ダイアログが閉じたか、その間に URL が変わった
            self._fetching = None
            try:
                text, kind = fut.result()
            except Exception as e:  # noqa: BLE001
                self._url_error = str(e) or repr(e)
                self._refresh()
                return
            self._from_url.origin = url
            self._prepare(self._from_url, text, kind, url)
            self._refresh()

        # 通信だけでコレクションに触らないので uses_collection=False（taskman.py の説明のとおり）
        mw.taskman.run_in_background(task, on_done, uses_collection=False)
        self._refresh()

    def _check_url_dupes(self, url: str) -> None:
        """url が取り込み済みの文書の Source と同じなら、URL 欄の下に文書ごとに 1 行で出す。取り込みは止めない。"""
        lines = [doc_label(mw.col, docid) for docid in core.docs_with_source(mw.col, url)]
        if lines:
            n = len(lines)
            lines.insert(0, f"Warning: {core.plural(n, 'document')} already "
                            f"{'has' if n == 1 else 'have'} this URL as the source.")
        _show_lines(self.url_dupes, lines)

    def _prepare(self, src: _Article, text: str, kind: str, url: str) -> None:
        """src（URL かファイル）の取り込む文書を import.js の irImport で作り、src.prepared か src.error に入れる。
        kind は core.read_article の種類で、html なら Readability で本文を取り出す。URL の HTML は、ページのスクリプトを
        動かしてから読む（_WebArticle）。その前に、text（fetch_url が読んだ、サーバーが送った HTML）に Readability が記事を
        見つけるかを確かめる。見つけなければ、_WebArticle はページが記事を描くのを待つ。作り終わる前に src の元が
        替わっていたら（seq が違う）、結果を捨てる。ファイルなら重複の警告も出す。"""
        seq = src.seq

        def done(result) -> None:
            if self._closed or seq != src.seq:
                return
            if result is None or result.get("error"):
                src.error = result and result["error"] or "the import script did not return a result"
            else:
                src.prepared = result
                if src is self._from_file:
                    self._check_file_dupes(result)
            self._refresh()

        if kind == "html" and url:
            def checked(result) -> None:
                if not self._closed and seq == src.seq:
                    src.page = _WebArticle(self, url, bool(result and result.get("error")), done)

            self._page.call("irReadArticle", [text, url], checked)
        else:
            self._page.call("irImport", [text, kind, url], done)

    # ------------------------------------------------ file

    def choose_file(self) -> None:
        global _last_dir
        # 静的関数の QFileDialog は macOS では標準のファイル選択（NSOpenPanel）を使う
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose an article to import", _last_dir,
            "Web pages, text and Markdown (" + " ".join("*" + e for e in core.IMPORT_EXTS) + ")")
        if not path:
            return
        _last_dir = os.path.dirname(path)
        self._set_file(path)

    def _pick_deck(self, deck_id: int, name: str) -> None:
        self._deck_id, self._deck_name = deck_id, name
        self.deck.setText(menu_text(name))

    def _set_file(self, path: str) -> None:
        """path（Choose File ... で選んだファイル）を取り込むファイルにする。"""
        try:
            with open(path, "rb") as f:
                text, kind = core.read_article(f.read(), path)
        except Exception as e:  # noqa: BLE001
            showWarning(f"PBIR: could not read the file: {e!r}", parent=self)
            return
        self._from_file.reset(os.path.basename(path))
        self.file_label.setText(self._from_file.origin)
        self.remove_file.show()
        self.file_dupes.hide()
        self._prepare(self._from_file, text, kind, "")
        self._refresh()

    MAX_DUPE_LINES = 5  # ファイルの重複の警告に出す文書の数。残りは数だけ出す

    def _check_file_dupes(self, prepared: dict) -> None:
        """ファイルの段落が取り込み済みの文書の原本にもあれば、File の行の下に、文書ごとに共通の段落の数を出す
        （core.shared_paragraphs。全部が同じでなくても出す）。取り込みは止めない。"""
        texts = core.prepared_texts(prepared)
        found = core.shared_paragraphs(mw.col, texts)
        if not found:
            _show_lines(self.file_dupes, [])
            return
        total = len(texts)
        n = len(found)
        lines = [f"Warning: paragraphs of this file are already in {core.plural(n, 'document')}."]
        for docid, k in found[:self.MAX_DUPE_LINES]:
            lines.append(f"{k} of {core.plural(total, 'paragraph')}: {doc_label(mw.col, docid)}")
        if n > self.MAX_DUPE_LINES:
            lines.append(f"... and {n - self.MAX_DUPE_LINES} more (PBIR \u2192 Check Duplicates lists them all after import).")
        _show_lines(self.file_dupes, lines)

    def clear_file(self) -> None:
        """ファイルを外す。URL から読み込んだ文書があれば、それがプレビューに戻る。"""
        self._from_file.reset(None)
        self.file_label.setText("No file chosen")
        self.remove_file.hide()
        self.file_dupes.hide()
        self._refresh()

    # ------------------------------------------------ preview

    def _url_status(self) -> str:
        url = self.url.text().strip()
        if not url:
            return ""
        if self._fetching or self._fetch_timer.isActive():
            return f"Loading {url} ..."
        if self._url_error:
            return f"Could not load {url}: {self._url_error}"
        return ""

    def _refresh(self) -> None:
        """今の状態に合わせてプレビュー、説明、OK を揃える。

        プレビューに出すのは、ファイルを選んでいればファイル、いなければ URL から読み込んだ文書。
        """
        has_file = self._from_file.origin is not None
        src = self._from_file if has_file else self._from_url
        prepared, origin, error = src.prepared, src.origin, src.error
        waiting = None  # プレビューに出すものが無いときの説明
        if prepared is None and origin is not None:
            waiting = (f"Could not extract the article from {origin}: {error}." if error else
                       f"Extracting the article from {origin} ...")
        lines = []
        self._ready = None
        if prepared is None:
            self._show_preview(None)
            lines.append(waiting or self._url_status() or
                         "Paste a URL, or choose a file. The article is shown on the right "
                         "as it will be imported.")
        else:
            n = len(prepared["paragraphs"])
            if not n:
                self._show_preview(None)
                lines.append(f"Cannot import {origin}: no paragraphs found in the article.")
            else:
                self._ready = prepared
                if self._shown is not prepared:
                    self._show_preview(core.preview_html(prepared, night=theme_manager.night_mode), prepared)
                lines.append(f"Showing {origin}: {core.plural(n, 'paragraph')}, {core.plural(n, 'card')}.")
            if has_file and self.url.text().strip():
                lines.append("The file is imported. The URL is recorded as the source; "
                             "the page loaded from it is not imported.")
                if self._url_status():
                    lines.append(self._url_status())
        self.summary.setText("\n".join(lines))
        self.ok.setEnabled(self._ready is not None)

    def _show_preview(self, page, prepared=None) -> None:
        """page を右に出す。None なら空にする。prepared はその元の文書（同じものを出し直さないため）。"""
        if page is None:
            if self._shown is None and self._preview_path is not None:
                return
            page = _BLANK
        self._shown = prepared
        # setHtml は 2 MB を超える内容を出せない（data: URL にして読み込むため。Qt の
        # QWebEngineView::setHtml の説明）。画像を埋め込んだ記事は超えるので、一時ファイルに書いて読み込む
        self._remove_preview_file()
        fd, self._preview_path = tempfile.mkstemp(prefix="ir-preview-", suffix=".html")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(page)
        self.preview.load(QUrl.fromLocalFile(self._preview_path))

    def _remove_preview_file(self) -> None:
        if self._preview_path:
            try:
                os.remove(self._preview_path)
            except OSError:
                pass
            self._preview_path = None

    def done(self, r: int) -> None:
        self._closed = True
        self._fetch_timer.stop()
        self._from_url.reset(None)
        self._remove_preview_file()
        super().done(r)

    def accept(self) -> None:
        """OK でプレビューに出ている文書を取り込む。Source は URL 欄。閉じるのは成功したときだけ。

        まず文書の web の画像を裏でダウンロードし（fetch_images。その間はダイアログを触れない）、済んだら画像を media の
        ファイルにして（core.store_images）、その名前と大きさを文書に入れ（import.js の irPlaceImages）、取り込む（_import）。
        失敗したら警告を出してダイアログを開いたままにし、入力をそのまま直せるようにする。
        """
        if self._ready is None:
            return
        prepared, deck, source = self._ready, self._deck_name, self.url.text().strip()
        # 画像を頼むときの Referer は記事のページ。ファイルを取り込むときは付けない
        referer = "" if self._from_file.origin is not None else self._from_url.origin
        urls = [src for src in prepared["images"] if not src.startswith("data:")]
        self.setEnabled(False)
        QueryOp(parent=self, op=lambda _col: fetch_images(urls, referer),
                success=lambda fetched: self._place(prepared, deck, source, fetched)
                ).failure(self._failed).without_collection().with_progress(
                    "Downloading the article's images").run_in_background()

    def _place(self, prepared: dict, deck: str, source: str, fetched: dict) -> None:
        if self._closed:
            return
        docid = core.new_docid()
        try:
            placed = core.store_images(mw.col, docid, prepared["images"], fetched,
                                       size_of=lambda data: image_info(data)[1])
        except Exception as e:  # noqa: BLE001
            self._failed(e)
            return

        def done(result) -> None:
            if result is None:
                self._failed(RuntimeError("the import script could not place the images"))
            else:
                self._import(docid, result, deck, source)

        self._page.call("irPlaceImages", [prepared["html"], prepared["paragraphs"], placed], done)

    def _import(self, docid: str, prepared: dict, deck: str, source: str) -> None:
        if self._closed:
            return
        try:
            n = core.import_article(mw.col, docid, prepared, deck, source_url=source)
        except Exception as e:  # noqa: BLE001
            self._failed(e)
            return
        super().accept()
        mw.reset()
        tooltip(f"Imported {n} paragraph notes (doc {docid})")

    def _failed(self, e: Exception) -> None:
        self.setEnabled(True)
        showWarning(f"PBIR: import failed: {e!r}", parent=self)


_USER_AGENT = "Mozilla/5.0 (Anki PBIR addon)"
# URL の中で % 表記にしない ASCII の記号（区切りと、すでに % 表記になっている部分の %）。英数字と _ . - ~ は quote が残す
_URL_SAFE = "!#$%&'()*+,/:;=?@[]"


def ascii_url(url: str) -> str:
    """url を ASCII だけの形にする。ホスト名の ASCII でない文字は Punycode に、ほかの ASCII でない文字と空白は UTF-8 の
    % 表記にする（ブラウザがアドレスを送るときと同じ）。すでに ASCII だけの URL は変わらない。

    urlopen は ASCII でない文字や空白のある URL を読めない（https://ja.wikipedia.org/wiki/猫 は UnicodeEncodeError、
    空白は InvalidURL。Anki 26.09.2 の Python 3.13 で確かめた）。日本語のページのアドレスや、記事の中の画像のアドレスには
    そういうものがある。Referer のヘッダも同じ（ヘッダは latin-1 でしか送れない）。
    """
    parts = urlsplit(url.strip())
    netloc = parts.netloc
    if not netloc.isascii():
        try:
            netloc = netloc.encode("idna").decode("ascii")
        except UnicodeError:
            netloc = quote(netloc, safe=_URL_SAFE)
    return urlunsplit((parts.scheme, netloc, *(quote(p, safe=_URL_SAFE) for p in parts[2:])))


def _request(url: str, referer: str = "") -> Request:
    """url を読むための Request。url と referer は ASCII の形にする（ascii_url）。"""
    headers = {"User-Agent": _USER_AGENT}
    if referer:
        headers["Referer"] = ascii_url(referer)
    return Request(ascii_url(url), headers=headers)


def fetch_url(url: str) -> tuple:
    """URL を読む。戻り値は core.read_article と同じ (文字列, 種類) で、読み方もファイルと同じ。サーバーの言う平文
    （text/plain）は、拡張子と同じく平文。"""
    with urlopen(_request(url), timeout=30) as r:
        return core.read_article(r.read(), urlparse(url).path, plain=r.headers.get_content_type().lower() == "text/plain",
                                 http_charset=r.headers.get_content_charset())


def fetch_images(urls: list, referer: str) -> dict:
    """urls の画像を並行してダウンロードする。戻り値はアドレス → (中身, MIME)（core.store_images の fetched）。
    取れなかった画像は入らない（文書では web のアドレスのまま残る）。"""
    with ThreadPoolExecutor(max_workers=8) as pool:
        images = pool.map(lambda url: _fetch_image(url, referer), urls)
        return {url: image for url, image in zip(urls, images) if image}


def _fetch_image(url: str, referer: str):
    """url の画像の (中身, MIME)。2xx の答えで（urlopen はほかの答えで HTTPError を出す）、MIME が image/* か、
    Qt が画像として読めるものだけ。それ以外は None。"""
    try:
        with urlopen(_request(url, referer), timeout=30) as r:
            mime, data = r.headers.get_content_type().lower(), r.read()
    except Exception:  # noqa: BLE001  画像が取れなくても取り込みは続ける
        return None
    if not mime.startswith("image/"):
        fmt = image_info(data)[0]
        mime = "image/" + fmt if fmt else ""
    return (data, mime) if data and mime else None


def image_info(data: bytes) -> tuple:
    """Qt が data のヘッダから読む画像の形式（jpeg、png など。画像として読めなければ空文字）と、表示される向きの
    (幅, 高さ)（分からなければ None）。画像の中身は読まない。

    QImageReader.size() は EXIF の向きを直す前の大きさなので（Anki 26.09.3 の Qt 6.11 で確かめた）、向き 5〜8（90 度回す）は
    幅と高さを入れ替える。SVG は大きさを返さない。Qt は width と height の無い SVG にも viewBox から大きさを
    返すが（viewBox="0 0 40 10" なら 40×10）、Chromium はその SVG を列の幅で出す（Qt WebEngine 6.11 で確かめた）。
    """
    buf = QBuffer()
    buf.setData(QByteArray(data))
    buf.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buf)
    fmt, size = bytes(reader.format()).decode(), reader.size()
    if fmt == "svg" or size.isEmpty():
        return fmt, None
    w, h = size.width(), size.height()
    if reader.transformation() & QImageIOHandler.Transformation.TransformationRotate90:
        w, h = h, w
    return fmt, (w, h)


def as_png(data: bytes):
    """Qt が読める画像の中身を PNG にしたもの。読めなければ None。貼り付けた TIFF などを保存するとき（core.as_png）に使う。"""
    image = QImage.fromData(QByteArray(data))
    if image.isNull():
        return None
    out = QByteArray()
    buf = QBuffer(out)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    return bytes(out) if image.save(buf, "PNG") else None


def doc_label(col, docid: str) -> str:
    """重複の警告と PBIR → Check Duplicates で、文書を見分けるための 1 行。
    取り込んだ日時（DocId は取り込んだ時刻のミリ秒の 16 進。core.new_docid）、デッキ、DocId、原本の最初の見出しか段落。"""
    try:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(int(docid, 16) / 1000))
    except ValueError:
        when = "?"
    decks = ", ".join(sorted(col.decks.name(did) for did in core.doc_decks(col, docid)))
    snippet = core.doc_snippet(col, docid)
    return f"imported {when} into {decks}, doc {docid}" + (f": {snippet}" if snippet else "")


def on_import() -> None:
    ImportDialog().exec()


# ---------------------------------------------------------------- Check Duplicates

def check_duplicates() -> None:
    """PBIR → Check Duplicates。取り込み済みの文書どうしの重複を調べ、結果を文字で出す。見るのはアドオンのノートだけ
    （core.library_duplicates。比べ方は取り込みダイアログの警告と同じ）。原本を全部読むので裏で動かす。何も変えない。"""
    QueryOp(parent=mw, op=_duplicates_report,
            success=lambda text: showText(text, parent=mw, title="PBIR: Duplicates", copyBtn=True)
            ).with_progress("Checking documents for duplicates").run_in_background()


def _duplicates_report(col) -> str:
    r = core.library_duplicates(col)
    n = r["docs"]
    out = [f"Checked {core.plural(n, 'document')} (only notes of the add-on's note types).", ""]
    if not r["same_source"] and not r["shared"]:
        out.append("No duplicates found.")
        return "\n".join(out)
    if r["same_source"]:
        out.append(f"Same source URL ({len(r['same_source'])}):")
        for src, docids in r["same_source"]:
            out.append(f"  {src}")
            out += [f"    {doc_label(col, d)}" for d in docids]
        out.append("")
    if r["shared"]:
        out.append(f"Shared paragraphs ({core.plural(len(r['shared']), 'pair')}):")
        for a, b, k in r["shared"]:
            out.append(f"  {core.plural(k, 'paragraph')} in common:")
            for d in (a, b):
                out.append(f"    {doc_label(col, d)} ({r['paras'][d]} paragraphs)")
        out.append("")
    out.append("To see a document's cards, search for DocId:<doc> in the Browser.")
    return "\n".join(out)
