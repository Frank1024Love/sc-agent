import importlib.util
from pathlib import Path
import tempfile


CHAT_HISTORY_SOURCE = Path(__file__).resolve().parents[1] / "agent" / "chat_history.py"


def _load_history(data_dir: str):
    spec = importlib.util.spec_from_file_location("chat_history_selected_context_test", CHAT_HISTORY_SOURCE)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    module.DATA_DIR = data_dir
    module.HISTORY_DB = str(Path(data_dir) / "chat_history.db")
    module._schema_initialized = False
    return module


def test_selected_context_migrates_and_round_trips():
    with tempfile.TemporaryDirectory() as data_dir:
        module = _load_history(data_dir)
        module.init_schema()
        selected = [{
            "block_id": "entities:abc",
            "entity_type": "requirement",
            "entity_id": "req-1",
        }]

        module.save_message(
            "thread-1",
            "user",
            "只分析这一条",
            run_id="run-1",
            selected_context=selected,
        )

        conversation = module.get_conversation("thread-1")
        assert conversation["messages"][0]["selected_context"] == selected
        assert conversation["turns"][0]["user_message"]["selected_context"] == selected
