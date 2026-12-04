"""
Jutawanpro - pembaca konfigurasi .env (tanpa kebergantungan luar).

Permintaan pengguna: semua kunci/rahsia disimpan dalam fail .env.
Fail .env dibaca dari (ikut keutamaan):
  1) <folder data>/.env   -> %LOCALAPPDATA%\\Jutawanpro\\.env  (atau data/ masa dev)
  2) <folder projek>/.env -> sebelah app.py (mudah masa dev)

Keutamaan nilai bila dibaca:
  nilai dari .env  ->  tetapan dalam DB (settings)  ->  default

Dengan cara ini, kalau pengguna letak kunci dalam .env ia diguna; kalau tidak,
tetapan lama dalam Settings app masih berfungsi (serasi ke belakang).

PENTING KESELAMATAN:
  - PC keluarga: letak SUPABASE_ANON_KEY sahaja (selamat diedar).
  - PC anda (admin): boleh tambah SUPABASE_SERVICE_KEY (JANGAN edar ke PC lain).
"""
import os

from . import database as db

_ENV_CACHE = None  # dict nilai dari fail .env (dibaca sekali)


def _candidate_paths():
    paths = []
    try:
        paths.append(os.path.join(db.data_dir(), ".env"))
    except Exception:
        pass
    # sebelah folder projek (dev): backend/ -> induk
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    paths.append(os.path.join(root, ".env"))
    return paths


def _parse_env_file(path):
    out = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key:
                    out[key] = val
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return out


def load_env(force=False):
    """Baca fail .env (sekali, cache). Gabung semua fail; yang pertama menang."""
    global _ENV_CACHE
    if _ENV_CACHE is not None and not force:
        return _ENV_CACHE
    merged = {}
    for p in reversed(_candidate_paths()):  # isi dulu yang rendah, timpa dengan tinggi
        merged.update(_parse_env_file(p))
    _ENV_CACHE = merged
    return merged


def get(key, db_key=None, default=""):
    """Dapatkan nilai konfigurasi: .env -> os.environ -> DB setting -> default."""
    env = load_env()
    if key in env and env[key]:
        return env[key]
    if os.environ.get(key):
        return os.environ[key]
    if db_key:
        v = db.get_setting(db_key, None)
        if v:
            return v
    return default


def env_file_path():
    """Laluan .env utama (dalam folder data) untuk dipaparkan/dicipta."""
    return _candidate_paths()[0]


def env_has(key):
    env = load_env()
    return bool(env.get(key)) or bool(os.environ.get(key))


_TEMPLATE = """# ============================================================
#  Jutawanpro - fail rahsia (.env)
#  Isi nilai di bawah. JANGAN kongsi fail ini.
#
#  PC KELUARGA: isi SUPABASE_URL + SUPABASE_ANON_KEY sahaja.
#  PC ANDA (admin): boleh tambah SUPABASE_SERVICE_KEY juga.
#  JANGAN letak SERVICE KEY di PC keluarga (bahaya!).
# ============================================================

SUPABASE_URL=
SUPABASE_ANON_KEY=

# Hanya di PC anda sendiri (untuk Tarik Leads). Biar kosong di PC keluarga.
SUPABASE_SERVICE_KEY=

# Kunci Google Gemini untuk jana iklan media sosial (pilihan).
# Dapatkan percuma: https://aistudio.google.com/apikey
GEMINI_API_KEY=
"""


def ensure_template():
    """Cipta .env contoh di folder data jika belum wujud (mudah untuk pengguna isi)."""
    path = env_file_path()
    try:
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                f.write(_TEMPLATE)
    except Exception:
        pass
    return path
