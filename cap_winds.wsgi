#!/var/www/cap_winds_app/venv/bin/python3
import sys
import os

sys.path.insert(0, '/var/www/cap_winds_app')

# Found 2026-12-04 while building the Ground Team MEF: under mod_wsgi
# (clean Apache env, no shell profile), rasterio/GDAL resolves the
# system's libproj.so (9.9.0, PGDG) rather than its own bundled one, but
# without this env var it still reads its OWN bundled (older, schema-v6)
# proj_data/proj.db -- a version mismatch that makes every CRS transform
# (rasterio.warp.transform) silently fail and get swallowed by callers'
# broad except-return-None/{} handling (mission_taf_extract.py's
# point_rowcol/load_rrfs_bands and anything built on them). Pointing PROJ
# at the system's matching data dir fixes it for the whole process.
os.environ.setdefault('PROJ_DATA', '/usr/share/proj')
os.environ.setdefault('PROJ_LIB', '/usr/share/proj')

from app import app as application

