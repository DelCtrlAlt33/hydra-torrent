"""The version details built into HydraTorrent.exe (see build_installer.py)."""


def text(version: str) -> str:
    """A PyInstaller version file for a version such as "1.5.3"."""
    parts = [int(p) for p in version.split(".")]
    numbers = tuple((parts + [0, 0, 0, 0])[:4])
    fields = {
        "CompanyName": "Hydra Torrent",
        "FileDescription": "Hydra Torrent",
        "FileVersion": version,
        "InternalName": "HydraTorrent",
        "LegalCopyright": "MIT licence. https://hydratorrent.org",
        "OriginalFilename": "HydraTorrent.exe",
        "ProductName": "Hydra Torrent",
        "ProductVersion": version,
    }
    strings = ", ".join(f"StringStruct({k!r}, {v!r})" for k, v in fields.items())
    return (
        "VSVersionInfo(\n"
        f"  ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}, mask=0x3f, flags=0x0,"
        " OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),\n"
        f"  kids=[StringFileInfo([StringTable('040904B0', [{strings}])]),\n"
        "        VarFileInfo([VarStruct('Translation', [1033, 1200])])]\n"
        ")\n"
    )
