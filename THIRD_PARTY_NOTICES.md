# Third-party notices

ManiMind's original code, prompts, documentation and new teaching examples are
covered by the root [MIT license](LICENSE). The following material retains its
own copyright and license. The project license does not relicense third-party
papers, fonts, dependencies, model weights or user-provided media.

## Bundled material

| Location | Source and copyright | License and changes |
| --- | --- | --- |
| `resources/skills/manim/components.py` (`transform_glyphs`) | [MF-Tools 1.4.10](https://github.com/TheMathematicFanatic/MF_Tools), copyright 2024 John Connell | [Retained MIT notice](resources/skills/manim/licenses/MF-Tools.txt). Glyph mapping adapted into one native-Manim scene function; no backend detection, plugin package or renderer is bundled. Other array/graph functions are original project examples. Selection and hashes: [SOURCE.json](resources/skills/manim/SOURCE.json). |
| `resources/skills/manim/licenses/manim-dsa.txt` | Original `manim-dsa` 0.4.0 package metadata by Fabio Missagia | Upstream MIT declaration and example references retained as provenance only. No manim-dsa runtime code is bundled; the package did not include a separate full license file. |
| `resources/skills/html-animation/assets/template.html` | [Unclecheng-li/AI_Animation](https://github.com/Unclecheng-li/AI_Animation/tree/3d17ba3eb0b0ea631b593bc646b01b83c8d861e4), copyright 2026 Unclecheng | [MIT notice](resources/skills/html-animation/LICENSE). One selected card-wall template; its original bytes are retained. Repeated project instructions and the upstream skill copy were retired after the text ablation. File provenance, export adaptation and retirement reasons are in [SOURCE.json](resources/skills/html-animation/SOURCE.json). |
| `resources/skills/html-animation/fonts/` | [Google Fonts](https://github.com/google/fonts): ZCOOL KuaiLe, Baloo 2 and Long Cang; copyright holders are listed in each font's notice | SIL Open Font License 1.1; retained [font license files](resources/skills/html-animation/fonts/). Fonts are bundled locally, not installed system-wide. |
| `resources/skills/mathematician-humanizer/` | [Mathematician-Humanizer](https://github.com/proffitteoy/Mathematician-Humanizer/tree/82013b34476389d39d92a16ab78fc4291207e152); the retained upstream reference notice credits Siqi Chen, 2025 | [MIT reference notice](resources/skills/mathematician-humanizer/references/upstream-LICENSE.txt). Project-specific narration and workflow adaptations are recorded in [SOURCE.json](resources/skills/mathematician-humanizer/SOURCE.json); this is an adapted resource, not an unmodified mirror. |
| The Cherniavskii et al. (2022) PDF in `inputs/papers/` | *Acceptability Judgements via Examining the Topology of Attention Maps*, by Daniil Cherniavskii, Eduard Tulchinskii, Vladislav Mikhailov, Irina Proskurina, Laida Kushnareva, Ekaterina Artemova, Serguei Barannikov, Irina Piontkovskaya, Dmitri Piontkovski and Evgeny Burnaev | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), as linked by the [arXiv record](https://arxiv.org/abs/2205.09630v2) and the [ACL policy](https://aclanthology.org/faq/copyright/). [Published paper](https://aclanthology.org/2022.findings-emnlp.7/), DOI: [10.18653/v1/2022.findings-emnlp.7](https://doi.org/10.18653/v1/2022.findings-emnlp.7). Included as a research input; this change does not modify the PDF. The accompanying `inputs/notes/note.md` is a project reading note, not the authors' text or an endorsement. |

## External software and models

The pinned `style-compiler` dependency is installed from
[Mathematician-Humanizer@82013b3](https://github.com/proffitteoy/Mathematician-Humanizer/tree/82013b34476389d39d92a16ab78fc4291207e152)
under its [MIT license](https://github.com/proffitteoy/Mathematician-Humanizer/blob/82013b34476389d39d92a16ab78fc4291207e152/LICENSE),
copyright 2026 proffitteoy. Python and media-rendering dependencies keep their own
licenses; see [pyproject.toml](pyproject.toml), the root
[package manifest](package.json) and [lockfile](package-lock.json).

The CSS slot validator uses [tinycss2](https://github.com/Kozea/tinycss2/)
(`>=1.4,<2`, verified with [1.5.1](https://pypi.org/project/tinycss2/1.5.1/)),
copyright 2013–2020 Simon Sapin and contributors, under the BSD 3-Clause license.
It parses CSS rules and tokens so function or attribute commas do not split
selector lists. Its dependency [webencodings 0.6.1](https://pypi.org/project/webencodings/0.6.1/),
copyright 2012 Simon Sapin, also uses BSD 3-Clause. These are installed Python
dependencies; ManiMind does not vendor or modify their source.

Manim CE / ManimGL, FFmpeg, Chromium, speech and ASR engines are installed
separately. Model weights and voice recordings are not shipped in this Git
repository. Check the selected software, weights, service and input-media terms
when using or distributing a video.

## Removed legacy material

On 2026-11-29 the legacy `pdf/` package's auxiliary scripts, reference manuals
and restrictive Anthropic license notice were removed from the current tree.
That notice did not grant general redistribution rights. `pdf/SKILL.md` is now
an original description of ManiMind's existing `pypdf` text ingestion; it does
not include or relicense the removed package.

The old adapted Manim skill lacked a verifiable upstream URL, version and
license. It was replaced with original instructions derived from the current
worker contract and links to official Manim documentation. It is no longer
imported by the third-party sync script. These changes do not resolve or alter
the rights attached to files in earlier Git history.

HyperFrames references were previously retired. Detailed selection, adaptation
and retirement records are maintained in [第三方整合](docs/第三方整合.md).
