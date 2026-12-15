"""架空データで 36bc72f の挙動を再現する。期待値は同じディレクトリの README.md 第2節を参照。

リポジトリ直下で python3 docs/llmops-eval-01/check_current.py
または python3 /path/to/check_current.py /path/to/llmops-stack
Python 標準ライブラリのみ使用。API、ファイル出力先は試験用に差し替える。
"""
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.dont_write_bytecode = True
app = (Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()) / "front/jobs/app"


sys.path.insert(0, str(app))


def module(name):
    spec = importlib.util.spec_from_file_location(name, app / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def trace(tid, docs=True):
    return dict(id=tid, input="製品Aの動作温度は？", output="10～20℃です。",
                observations=[dict(name="dataset_retrieval",
                                   output=dict(documents=[dict(page_content="動作温度 10～20℃")]))] if docs else [])


def run(scorer, traces, scores):
    def get(path, params=None):
        if path == "/api/public/traces":
            page = params.get("page", 1)
            size = params["limit"]
            start = (page - 1) * size
            return {"data": list(traces.values())[start:start + size],
                    "meta": {"totalPages": (len(traces) + size - 1) // size}}
        return traces[path.rsplit("/", 1)[1]]

    def post(path, body):
        scores.append(body)
        return {}

    with patch.object(scorer, "_get", get), patch.object(scorer, "_post", post):
        return scorer.run_once(log=lambda message: None)


def examine(output_dir):
    scorer = module("langfuse_scorer")
    regression = module("regression_check")
    with patch.dict(sys.modules, {"langfuse": SimpleNamespace(get_client=None)}):
        fetch = module("fetch_experiment_run")

    scorer.LF_PK = scorer.LF_SK = "test"
    os.environ["SCORER_WRITEBACK"] = "1"
    scorer.STATE = str(output_dir / "scorer.json")
    scorer.JUDGE_URL = "http://example.invalid/"
    with patch.object(scorer, "_judge_grounding", return_value=(True, "test")):
        events, reports = {str(i): trace(str(i)) for i in range(21)}, []
        run(scorer, events, reports)
        run(scorer, events, reports)
        print("R1  新着21件を2周。採点済み", len(reports), "件、未処理", len(events) - len(reports), "件")
        reports = []
        run(scorer, {"late": trace("late", False)}, reports)
        run(scorer, {"late": trace("late", True)}, reports)
        print("R2  同一IDで次周に文書が到着。採点", len(reports), "件")

    def answer(*args, **kwargs):
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": "判定できません"}}]}).encode())

    reports = []
    with patch("urllib.request.urlopen", side_effect=answer):
        run(scorer, {"format": trace("format")}, reports)
    print("R3  判定器が指定形式を返さない。書き戻し", [row["value"] for row in reports])

    messages = {"messages": [{"role": "system", "content": "<context>根拠</context>"},
                             {"role": "user", "content": "<context>ユーザーが入力した長い文字列</context>"}]}
    lf = SimpleNamespace(api=SimpleNamespace(trace=SimpleNamespace(get=lambda mid: SimpleNamespace(input=messages))))
    print("R4  systemとuserに同名タグ。抽出値", fetch._retrieved(lf, "test"))

    base = {"1": 1, "2": 1}
    path = output_dir / "candidate.jsonl"
    path.write_text('{"qid": "1", "answer": "OK", "scores": {"Correctness": 1}}\n'
                    '{"qid": "2", "answer": "Error: timeout"}\n', encoding="utf-8")
    result = regression.judge(base, regression.load(path))
    print("R5  候補の2問中1問が失敗。比較", result["n"], "対、回帰あり", result["regression"])
    try:
        regression.judge(base, {})
    except ZeroDivisionError:
        print("R6  共通の有効対がゼロ。ZeroDivisionError")
    else:
        print("R6  共通の有効対がゼロ。ゼロ除算なし")


if __name__ == "__main__":
    with TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True), \
            patch("socket.getaddrinfo", side_effect=RuntimeError("ネットワークは使用しません")):
        examine(Path(temp))
