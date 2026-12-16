# Paragraph-Based Incremental Reading

An add-on for Anki (desktop) for reading long texts paragraph by paragraph. You import an article, and each paragraph becomes a card. While studying, you read the paragraph with the rest of the article around it, edit the article in place, and make Cloze, Basic, True or False, Multiple Choice and Enumeration cards from the paragraph. The add-on's menu in Anki is **PBIR**.

The article itself is kept once, in a document file in Anki's media folder. Every card shows that document and every edit changes it. Anki schedules the cards as usual; the add-on adds no scheduling of its own.

## Contents

- `addon2/ir2/` The add-on.

To read a PDF with the add-on, use [pdf-to-ir-html](https://github.com/NihongoTopics/pdf-to-ir-html), a skill for Claude that turns a PDF into an HTML file the add-on can import.

## Installing

1. Download `Paragraph-Based-Incremental-Reading.ankiaddon` from the [latest release](https://github.com/NihongoTopics/Paragraph-Based-Incremental-Reading/releases/latest).
2. In Anki, open Tools → Add-ons → Install from file... and choose the downloaded file (or double-click the file).
3. Restart Anki. The PBIR menu appears in the menu bar.

To install from the source instead, copy the folder `addon2/ir2` into Anki's add-ons folder (in Anki, Tools → Add-ons → View Files opens it) and restart Anki.

The add-on is developed with Anki 26.09.2 on macOS. It is made for the desktop version of Anki; showing its cards in AnkiDroid and AnkiMobile is not supported.

## Getting started

1. **PBIR → New Deck** creates a deck PBIR with subdecks Tier 1 to Tier 8 and Trash, and a deck options preset PBIR.
2. **PBIR → Import ...** imports a web page (URL), an HTML, plain-text or Markdown file (Markdown is read as plain text, its marks as written). Choose a Tier as the deck. The article's images are downloaded and stored in Anki's media folder with the document, so it reads offline; an image that can't be downloaded keeps its web address. Lines over, under and through text, emphasis dots and small capitals stay as the article shows them.
3. Study the deck. On the front of a paragraph card you can edit the paragraph; on the back you can make cards from it (PBIR → Create).
4. Click a link to another part of the article, such as a footnote or a figure, to go there. **PBIR → Back** (Command-[ on macOS, Alt-Left Arrow on Windows and Linux) returns to where you were, and **PBIR → Forward** goes there again.

## License

The add-on is free software: you can redistribute it and/or modify it under the terms of the GNU Affero General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version. It is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See `LICENSE` for the full text.

`addon2/ir2/vendor/Readability.js` and `addon2/ir2/vendor/Readability-readerable.js` are from Mozilla Readability 0.6.0, licensed under the Apache License 2.0 (`addon2/ir2/vendor/Readability-LICENSE.md` and `Readability-Apache-2.0.txt`).
