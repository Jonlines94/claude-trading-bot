"""Loop Engine — research, test, learn, upgrade; live trading kept behind a gate."""
from pathlib import Path
import os
import yaml

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR", ROOT / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)


def load_config(path: str | os.PathLike | None = None) -> dict:
    p = Path(path) if path else ROOT / "config.yaml"
    with open(p) as f:
        cfg = yaml.safe_load(f)
    # env overrides (handy in Docker)
    if os.environ.get("OLLAMA_URL"):
        cfg["research"]["ollama_url"] = os.environ["OLLAMA_URL"]
    if os.environ.get("RESEARCH_PROVIDER"):
        cfg["research"]["provider"] = os.environ["RESEARCH_PROVIDER"]
    ks = cfg["risk"].get("kill_switch_file", "data/KILL")
    cfg["risk"]["kill_switch_path"] = str(DATA_DIR / Path(ks).name)
    return cfg
