# convert

convert is an agent skill for Windows that converts a local file to another format. You can install it in Claude Code, Codex, Gemini CLI, Cursor, GitHub Copilot, OpenCode and Windsurf.

It has a catalog of 2,165 conversions from 217 input formats: video, audio, images, camera RAW, PDF, Office, ebooks, markup, vector, CAD, fonts and archives. The converter programs are not included. The script downloads each one from its official source the first time a conversion needs it, checks it, and keeps it in a cache.

## Install

Run the command for your app in PowerShell. You need [Git](https://git-scm.com/downloads).

Claude Code:

```powershell
git clone https://github.com/EpicCodeWizard/convert-skill "$HOME\.claude\skills\convert"
```

Codex, Gemini CLI, Cursor, GitHub Copilot, OpenCode and Windsurf all read the same shared folder, so one command covers them:

```powershell
git clone https://github.com/EpicCodeWizard/convert-skill "$HOME\.agents\skills\convert"
```

Then start a new session and call the skill:

| App | How to call it | Skill docs |
|---|---|---|
| Claude Code | `/convert photo.png jpg` | [Claude Code](https://code.claude.com/docs/en/skills) |
| Codex CLI and IDE extension | `$convert photo.png jpg` | [Codex](https://developers.openai.com/codex/skills) |
| Gemini CLI | `convert photo.png to jpg` | [Gemini CLI](https://geminicli.com/docs/cli/skills/) |
| Cursor | `/convert photo.png jpg` | [Cursor](https://cursor.com/docs/skills) |
| GitHub Copilot CLI and VS Code | `/convert photo.png jpg` | [Copilot](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-skills) |
| OpenCode | `convert photo.png to jpg` | [OpenCode](https://opencode.ai/docs/skills/) |
| Windsurf | `convert photo.png to jpg` | [Windsurf](https://docs.windsurf.com/windsurf/cascade/skills) |

In every app you can also ask in plain language. The app must run on your Windows PC. If it asks, allow it to run the script, download files and write to the cache folder. The ChatGPT, Claude and Gemini websites cannot run this skill.

If you already have a skill folder named `convert`, rename or move it first. To update the skill later, run `git pull` in its folder.

### Requirements

- 64-bit Windows with Windows PowerShell 5.1, which Windows includes
- one of the apps above
- an internet connection the first time each tool is used
- about 4.5 GB of disk space if you end up using every tool
- WSL, only for reading `eot` fonts

You do not need to install Python. If Microsoft Office is installed, the script uses it for Office files. Otherwise it uses LibreOffice and says so in the result.

## Quick start

Type `/convert` (or your app's form from the table above), the file and the format you want, then any extra instructions in plain language:

```text
/convert photo.png jpg 50% lossy
/convert "C:\Videos\talk.mp4" mp3 trimmed from 0:10 to 0:25
/convert report.pdf png pages 2-3 at 150 dpi
```

The agent runs one script, checks the result and answers with the output path, its size and any quality limit. For the first example, the script prints lines like these:

```text
OK: C:\Pictures\photo.jpg (12,293 bytes)
tool: ImageMagick
used: imagemagick 7.1.2-39
```

The result is written next to the input file. The input is never changed, and an existing output is not replaced unless you ask for it.

## Usage from PowerShell

You can run the same script without an AI app:

```powershell
$convert = "$HOME\.claude\skills\convert\scripts\convert.ps1"
powershell -NoProfile -ExecutionPolicy Bypass -File $convert photo.png jpg -o quality=50
```

| Arguments | Result |
|---|---|
| `<file> <format> -o key=value` | Converts the file. Repeat `-o` for more options |
| `--out-dir <folder>` | Writes the result to another folder |
| `--force` | Replaces an existing output |
| `--options` | Explains every option |
| `--list <format>` | Lists the outputs for one input format |
| `--tools` | Lists every tool with its size, licence, official page and cache status |
| `--update [tool ...]` | Fetches newer releases of the cached tools, or of the tools you name |

[The catalog](references/catalog.md) lists every conversion, the tool that does it and its quality limits.

## Limits

- There is no direct `md` to `pdf` conversion. Convert to `docx` first, then to `pdf`.
- `dwf` files, and writing `pages`, `key` or `numbers`, are not supported. [The list of unsupported pairs](references/unsupported.md) gives the reasons.
- Ebooks with DRM cannot be converted.

## Configuration

| Environment variable | Effect |
|---|---|
| `CONVERT_CACHE` | Moves the cache. The default is `%LOCALAPPDATA%\convert-skill` |
| `CONVERT_PINNED=1` | Uses only the tested releases |
| `GITHUB_TOKEN` | Raises GitHub's request limit when the script looks up releases |

A small tool takes seconds to set up. The largest, LibreOffice, is a 359 MB download and took about 10 minutes in testing. Later conversions use the cache and work offline.

## Development

- `scripts/handlers/` contains the conversions and their settings.
- `scripts/recipes/` contains the download, check and setup steps for each tool.
- `scripts/catalog.json` lists the conversions the script accepts. `dev/make_catalog.py` rebuilds it from the handlers.
- `dev/make_packages.py` rebuilds the list of Python packages, and `dev/make_zip.py` builds a zip of the skill.

## Security

For each tool, the script:

1. Finds the newest official release and downloads it.
2. Checks the published checksum, the publisher's signature, or both.
3. Scans the file with Microsoft Defender.
4. Uses the release this skill was tested with if the newest one fails. The recipe for each tool stores that release's SHA-256.

A file that fails a check is never used, and the output says so on a `SECURITY:` line.

Four tools have weaker proof of origin:

- `unar` and UniConvertor have no published checksum or signature, so the script accepts only the exact files it was tested with.
- Newer Chromium and DjVuLibre releases are checked only against an MD5 from their own download site.

**Cached tools do not update themselves.** Run `--update` from time to time to get security fixes.

It skips the private Python and its packages. To fetch Python again, delete the cache folder. The package versions are fixed in `scripts/packages.json`.

## Uninstall

This deletes the skill and every tool it downloaded. If you installed it for another app, replace `.claude` with `.agents`:

```powershell
Remove-Item -Recurse -Force "$HOME\.claude\skills\convert", "$env:LOCALAPPDATA\convert-skill"
```

## License

The skill is under the [MIT License](LICENSE). The exception is `assets/libreoffice/check.hwp`, a test document from Apache Tika under the [Apache License 2.0](assets/libreoffice/check.hwp.LICENSE.txt). A user name inside it was replaced with x's.

Each downloaded tool has its own license, which `--tools` prints. Two are proprietary:

- RAR, used to write `rar` files, is shareware with a 40-day trial.
- The ODA converter, used for `dwg` files, is free to use.
