# PyInstaller recipe for the Mac app. Run through mac/build_app.py.
import os
import sys

ROOT = os.path.dirname(SPECPATH)
sys.path.insert(0, ROOT)
from config import VERSION

a = Analysis(
    [os.path.join(ROOT, 'hydra_mac.py')],
    pathex=[ROOT],
    datas=[
        (os.path.join(ROOT, 'static'), 'static'),
        (os.path.join(ROOT, 'geoip-country.mmdb'), '.'),
        (os.path.join(ROOT, 'mac', 'menubar.png'), 'mac'),
        (os.path.join(ROOT, 'mac', 'menubar@2x.png'), 'mac'),
    ],
    hiddenimports=['uvicorn.logging', 'uvicorn.loops.auto', 'uvicorn.protocols.http.auto',
                   'uvicorn.protocols.websockets.auto', 'uvicorn.lifespan.on'],
    excludes=['tkinter'],
)
exe = EXE(PYZ(a.pure), a.scripts, exclude_binaries=True, name='Hydra Torrent', console=False,
          target_arch='arm64', codesign_identity=os.environ.get('HYDRA_SIGN_IDENTITY') or None)
app = BUNDLE(
    COLLECT(exe, a.binaries, a.datas, name='Hydra Torrent'),
    name='Hydra Torrent.app',
    icon=os.path.join(SPECPATH, 'Hydra.icns'),
    bundle_identifier='org.hydratorrent.hydra',
    version=VERSION,
    info_plist={
        'CFBundleName': 'Hydra Torrent',
        'CFBundleDisplayName': 'Hydra Torrent',
        'CFBundleVersion': VERSION,
        'LSMinimumSystemVersion': '14.0',
        'LSApplicationCategoryType': 'public.app-category.utilities',
        'NSHighResolutionCapable': True,
        'NSHumanReadableCopyright': 'MIT licence',
        # The window shows a page served by Hydra itself on this Mac.
        'NSAppTransportSecurity': {'NSAllowsLocalNetworking': True},
        # What macOS shows when it asks the user for these.
        'NSDownloadsFolderUsageDescription': 'Hydra saves your downloads here.',
        'NSDocumentsFolderUsageDescription': 'You chose a folder in here for your downloads.',
        'NSDesktopFolderUsageDescription': 'You chose a folder in here for your downloads.',
        'NSRemovableVolumesUsageDescription': 'You chose a folder on this disk for your downloads.',
        'NSNetworkVolumesUsageDescription': 'You chose a folder on this network drive for your downloads.',
        'NSLocalNetworkUsageDescription':
            'Hydra uses your network to reach Plex, Jellyfin or a search server in your home, if you set one up.',
    },
)
