# Digitizing the card PDF

> Turn the scanned inventory-card PDF into enhanced page images and validated JSON, with OCR and a small vision LLM, on a GPU workstation.

`book-inventory-combined.pdf` holds 4,214 pages, each one photo of a typewritten 5×3 inventory card with handwritten additions (re-orders, costs, inventory counts). These scripts produce one enhanced image and one JSON record per page. The JSON imports with `bookstore import cards OUT` (the folder holding `json/`).

They are standalone tools for a heavy run, not part of the `bookstore` package: they need OpenCV, tesseract and an Ollama server, which the app does not.

## Stages

| Stage | Script | What it does |
| --- | --- | --- |
| 0 | `run.sh` | Extracts each page's JPEG losslessly (`pdfimages -j -p`), then runs the stages below; each one skips finished pages, so it can be stopped and run again |
| 1 | `enhance_ocr.py` | Enhances each page (background flattening, denoise, contrast with gamma, deskew, unsharp mask), detects blank pages and lined cards, and runs tesseract in two segmentation modes on a copy with the ruled lines removed. It also keeps the PDF's 2023 text layer |
| 2 | `llm_read.py` | `qwen3-vl:8b-instruct` reads the enhanced image with every OCR read as a hint and returns the card's fields through a JSON schema |
| 3 | `assemble.py` | Checks each field against the OCR, the 2023 Document AI entities and the card's arithmetic (list price less the discount is the cost), repairs the model's known slips, scores confidence and sends doubtful cards to review |
| 2b | `llm_read.py --verify` | Reads each review card again at a higher resolution, with the first reading and the problems found; stage 3 keeps whichever reading passes more checks |

## Running it

```bash
export TESSDATA_PREFIX=/path/to/tessdata      # eng.traineddata from tessdata_best
PYTHON=/path/to/venv/bin/python tools/digitize/run.sh book-inventory-combined.pdf work out legacy/combined_output.csv
```

The venv needs `opencv-python-headless numpy httpx rapidfuzz`, and Ollama must serve `qwen3-vl:8b-instruct`. Use the instruct tag: the default `qwen3-vl:8b` tag is the thinking model, which ignores `think: false` and runs out of tokens before it answers. Stage 1 takes about 4 minutes on 24 cores. Stage 2 takes about 5 s a card on one 16 GB GPU with Ollama's `NUM_PARALLEL=1`, so about 6 hours for the whole PDF.

## What the checks know about the cards

- **Arithmetic.** The pencilled cost is the list price less the discount. When the cost the model read is one digit away from that, it is corrected, because a handwritten digit is the likeliest misread. When only the dollars differ, the card was re-priced by typing a new dollar digit over the old one: the earlier price is recorded and nothing is flagged.
- **Counts and receipts.** Inventory counts are month and year ("8.84  1"). Receipts carry a day ("4-30-80  1"). A count the model put in the cost, or a receipt it put among the counts, is moved.
- **Ditto marks.** A `"` source is the publisher.
- **Evidence.** A typed field that no OCR read bears out (numbers must match digit for digit) lowers confidence, and for the title, author or price it sends the card to review.
