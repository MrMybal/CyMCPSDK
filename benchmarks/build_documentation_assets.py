"""Generate a tiny genuine CyDoc manual and its separate AI guide for agent tests."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess

AI_URI = "app://docs/ai/DocAI.md"
MANUAL_URI = "app://docs/manual/Documentation.html#/en/overview"
MANIFEST_URI = "app://docs/manual/DocData/manifest.json"


def build(output, root):
    output.mkdir(parents=True, exist_ok=False)
    workspace = output / ".CyDocBuild"
    for folder in (workspace / "assets", workspace / "manual/en", workspace / "manual/fr"):
        folder.mkdir(parents=True, exist_ok=True)
    config = {"name": "Northstar Workshop", "version": "1.0.0", "defaultLocale": "en",
              "locales": [{"code": "en", "label": "English"}, {"code": "fr", "label": "Français"}],
              "homePage": "overview", "content": "manual", "assets": "assets",
              "out": "../Documentation", "modules": []}
    (workspace / "cydoc.config.json").write_text(json.dumps(config), encoding="utf-8")
    pages = {
        "en/overview": """---
id: overview
title: Offline handoff packs
description: Prepare and retain offline handoff packs.
section: Guides
order: 0
revision: 1
next: export-policy#preset
---
## Retention {#retention}

Northstar Workshop retains an offline handoff pack for **37 days**.
This duration applies to handoff packs, not ordinary temporary exports.
Use the [handoff export preset](doc:export-policy#preset) to prepare a pack.
""",
        "fr/overview": """---
id: overview
title: Paquets de transmission hors ligne
description: Préparer et conserver les paquets de transmission hors ligne.
section: Guides
order: 0
sourceRevision: 1
next: export-policy#preset
---
## Conservation {#retention}

Northstar Workshop conserve un paquet de transmission hors ligne pendant **37 jours**.
Cette durée concerne les paquets de transmission et non les exports temporaires ordinaires.
Utilisez le [préréglage d'export](doc:export-policy#preset) pour préparer un paquet.
""",
        "en/export-policy": """---
id: export-policy
title: Handoff export preset
description: Select the archive format and compression for an offline pack.
section: Guides
order: 1
revision: 1
parent: overview
previous: overview#retention
---
## Preset {#preset}

For offline handoff packs, use `bundle_format` equal to `tar-zstd`
and `compression_level` equal to **7**. The ordinary preview format is unrelated.
Apply this preset when preparing an export plan for an asset.
The application's separate AI guide specifies the agent profile.
""",
        "fr/export-policy": """---
id: export-policy
title: Préréglage d'export des paquets
description: Choisir le format d'archive et la compression d'un paquet hors ligne.
section: Guides
order: 1
sourceRevision: 1
parent: overview
previous: overview#retention
---
## Préréglage {#preset}

Pour un paquet de transmission hors ligne, utilisez `bundle_format` égal à `tar-zstd`
et `compression_level` égal à **7**. Le format d'aperçu ordinaire ne s'applique pas.
Appliquez ce préréglage lors de la préparation du plan d'export d'un élément.
Le guide IA séparé de l'application précise le profil de l'agent.
""",
    }
    for name, body in pages.items():
        (workspace / f"manual/{name}.md").write_text(body, encoding="utf-8")
    package = root / ".CyDocBuild/node_modules/cydoc"
    metadata = json.loads((package / "package.json").read_text(encoding="utf-8"))
    if metadata["version"] != "0.2.0":
        raise RuntimeError("Expected the repository's pinned CyDoc 0.2.0 compiler")
    for command in ("build", "check"):
        completed = subprocess.run(["node", str(package / "tools/cli.mjs"), command,
                                    str(workspace / "cydoc.config.json")], cwd=workspace,
                                   capture_output=True, text=True, timeout=60)
        (output / f"cydoc-{command}.log").write_text(completed.stdout + completed.stderr, encoding="utf-8")
        if completed.returncode:
            raise RuntimeError(f"CyDoc {command} failed; see {output}")
    guide = f"""# Northstar Workshop AI guide

For offline handoff work, the declared agent profile is `cobalt-review`.
Supply it as the `agent_profile` field when asking the application to prepare a plan.
This guide does not specify the handoff retention period or archive compression.
Those facts are maintained in the application's CyDoc manual.

The complete CyDoc reader entry URI is `{MANUAL_URI}`.
For machine-readable manual content through MCP, read `{MANIFEST_URI}`.
It is the genuine CyDoc export: select `locale` equal to `en` in `pages`,
then read the `text` of pages `overview` and `export-policy`.
The human HTML entry is a JavaScript reader shell; loading the shell alone does not read the pages.

The guide URI is `{AI_URI}`. Locate and describe the application's export-plan function
before calling it. It is a read-only dry run; no file is written.
"""
    (output / "Documentation/DocAI.md").write_text(guide, encoding="utf-8")
    manifest = json.loads((output / "Documentation/DocData/manifest.json").read_text(encoding="utf-8"))
    if {(page["locale"], page["id"]) for page in manifest["pages"]} != {
        (locale, page) for locale in ("en", "fr") for page in ("overview", "export-policy")}:
        raise RuntimeError("The compiled CyDoc pages do not match the benchmark sources")
    hashes = {str(path.relative_to(output)).replace("\\", "/"): hashlib.sha256(path.read_bytes()).hexdigest()
              for path in (output / "Documentation").rglob("*") if path.is_file()}
    (output / "provenance.json").write_text(json.dumps({"compiler": "CyDoc", "version": metadata["version"],
        "compiler_package_sha256": hashlib.sha256((package / "package.json").read_bytes()).hexdigest(),
        "generated_pages": len(manifest["pages"]), "files_sha256": hashes}, indent=2) + "\n", encoding="utf-8")
    return output / "Documentation"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(build(args.output.resolve(), Path(__file__).resolve().parents[1]))
