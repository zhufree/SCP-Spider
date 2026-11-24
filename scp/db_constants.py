from pathlib import Path

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
CATE_DB_NAME = str(DATA_DIR / "scp_category_v2.db")
DETAIL_DB_NAME = str(DATA_DIR / "scp_detail_v2.db")
WORK_DB_NAME = str(DATA_DIR / "scp_work.db")
