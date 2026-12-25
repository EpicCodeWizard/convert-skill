# Conversions left out on purpose

| Input | Output | Why |
|---|---|---|
| `docx` | `pages` | Only Apple's apps can write this format |
| `pptx` | `key` | Only Apple's apps can write this format |
| `xlsx` | `numbers` | Only Apple's apps can write this format |
| `key` | `doc`, `xls` | A slide deck has no sensible form there. Use `pptx` or `pdf` |
| `numbers` | `doc`, `ppt` | A spreadsheet has no sensible form there. Use `xlsx` or `pdf` |
| `pages` | `ppt`, `xls` | A text document has no sensible form there. Use `docx` or `pdf` |
| `dwf` | anything | Needs the paid ODA Drawings SDK or Autodesk software |
| `dgn`, `dwg`, `dws`, `dwt`, `dxf`, `dwfx` | `dwf` | Needs the paid ODA Drawings SDK or Autodesk software |
| `dgn`, `dwg`, `dws`, `dwt`, `dxf` | `dwfx` | Needs the paid ODA Drawings SDK or Autodesk software |
| `dps`, `odp`, `pps`, `ppsx`, `ppt`, `pptm`, `pptx` | `swf` | No legitimate free tool writes slides as Flash |
| `gif`, `webp` | any audio format | These pictures have no sound |
| `cbz`, `cbr`, `cbc` | `txt`, `pdb` | Comic pages are pictures. Reading them needs OCR |

Files that stop with a clear message although their extension is supported:

- MicroStation V8 `dgn` drawings (only the older V7 format can be read)
- `ai` files saved without PDF compatibility
- ebooks with DRM
