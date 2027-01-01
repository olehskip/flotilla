"""Package the compiled Flotilla VS Code extension into a self-contained .vsix archive."""

import argparse
import json
import sys
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

CONTENT_TYPES = {
    "js": "application/javascript",
    "json": "application/json",
    "md": "text/markdown",
    "vsixmanifest": "text/xml",
}


def build_content_types_xml(extensions: set[str]) -> str:
    """Return OPC [Content_Types].xml with dotless extension defaults."""
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
    ]
    for ext in sorted(extensions):
        mime = CONTENT_TYPES.get(ext, "application/octet-stream")
        lines.append(f'  <Default Extension={quoteattr(ext)} ContentType={quoteattr(mime)}/>')
    lines.append("</Types>")
    return "\n".join(lines) + "\n"


def build_manifest_xml(pkg: dict, has_readme: bool) -> str:
    """Return extension.vsixmanifest XML matching package.json metadata."""
    name = str(pkg["name"])
    publisher = str(pkg["publisher"])
    version = str(pkg["version"])
    display_name = str(pkg.get("displayName") or name)
    description = str(pkg.get("description") or "")
    engine = str((pkg.get("engines") or {}).get("vscode") or "^1.95.0")
    ext_kind = ",".join(pkg.get("extensionKind") or ["workspace"])

    assets = [
        '    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true"/>'
    ]
    if has_readme:
        assets.append(
            '    <Asset Type="Microsoft.VisualStudio.Services.Content.Details" Path="extension/README.md" Addressable="true"/>'
        )

    return "\n".join(
        [
            '<?xml version="1.0" encoding="utf-8"?>',
            '<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011">',
            "  <Metadata>",
            f'    <Identity Language="en-US" Id={quoteattr(name)} Version={quoteattr(version)} Publisher={quoteattr(publisher)}/>',
            f"    <DisplayName>{escape(display_name)}</DisplayName>",
            f'    <Description xml:space="preserve">{escape(description)}</Description>',
            "    <Properties>",
            f'      <Property Id="Microsoft.VisualStudio.Code.Engine" Value={quoteattr(engine)}/>',
            f'      <Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value={quoteattr(ext_kind)}/>',
            "    </Properties>",
            "  </Metadata>",
            "  <Installation>",
            '    <InstallationTarget Id="Microsoft.VisualStudio.Code"/>',
            "  </Installation>",
            "  <Dependencies/>",
            "  <Assets>",
            *assets,
            "  </Assets>",
            "</PackageManifest>",
            "",
        ]
    )


def package_vsix(ext_root: Path, out_path: Path) -> Path:
    """Write a VSIX archive for ext_root to out_path and return out_path."""
    entry_js = ext_root / "out" / "extension.js"
    if not entry_js.is_file():
        raise FileNotFoundError(f"missing compiled entrypoint: {entry_js}")

    pkg_path = ext_root / "package.json"
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    readme_path = ext_root / "README.md"
    has_readme = readme_path.is_file()

    out_dir = ext_root / "out"
    js_files = sorted(
        file
        for file in out_dir.rglob("*.js")
        if "test" not in file.relative_to(out_dir).parts
    )

    extensions = {"vsixmanifest", "json", "js"}
    if has_readme:
        extensions.add("md")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", build_content_types_xml(extensions))
        zf.writestr("extension.vsixmanifest", build_manifest_xml(pkg, has_readme))
        zf.write(pkg_path, "extension/package.json")
        if has_readme:
            zf.write(readme_path, "extension/README.md")
        for js_file in js_files:
            rel = js_file.relative_to(ext_root).as_posix()
            zf.write(js_file, f"extension/{rel}")
    return out_path


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments and build the .vsix archive."""
    ext_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Package the Flotilla VS Code extension as a .vsix file.")
    parser.add_argument(
        "--out",
        type=Path,
        default=ext_root / "dist" / "flotilla-vscode.vsix",
        help="Destination .vsix file path.",
    )
    args = parser.parse_args(argv)
    try:
        output = package_vsix(ext_root, args.out)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
