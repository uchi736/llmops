"""Read-only HTML and optional projection of numeric metrics to HQ MLflow."""

from html import escape

from eval_contract import digest, require

LABELS = dict(hold="保留", fail="不合格", keep="据え置き", pending="承認待ち", **{"pass": "合格"})
REASONS = dict(
    no_cases="対象なし",
    unregistered="未登録",
    inactive="停止・期限切れ",
    version_mismatch="版不一致",
    conflict="報告競合",
    missing="未提出",
    count_or_version="件数・版不一致",
    operations="運用要件違反",
    critical="重大回帰",
    critical_incomplete="重大例の確認不足",
    coverage="件数・取得率・有効対率不足",
    regression="許容幅超過",
    uncertain="維持を確認中",
    target_missed="改善目標未達",
    target_uncertain="改善を確認中",
    maintained="維持",
    improved="改善",
    invalidated="比較無効",
    expired="計画期限切れ",
    independent_review="独立確認待ち",
    performance_unverified="測定条件未確認",
    public_required="公開評価未設定",
    missing_target="改善目標未設定",
)


EVENTS = dict(
    issued="計画発行",
    pulled="依頼取得",
    received="結果受領",
    approved="承認",
    rejected="差し戻し",
    prepared="切替準備",
    switched="切替確認",
    restored="旧版へ復旧",
    conflict="競合",
    invalidated="比較無効",
    projected="集計転記",
    progress="進捗",
)


def render(report, history, drill=False):
    def table(head, rows):
        def cells(values, tag):
            return "<tr>" + "".join(f"<{tag}>{escape(str(v))}</{tag}>" for v in values) + "</tr>"

        return (
            "<div><table><thead>"
            + cells(head, "th")
            + "</thead><tbody>"
            + "".join(cells(row, "td") for row in rows)
            + "</tbody></table></div>"
        )

    rows = []
    for record in report["rows"]:
        item, result, data = record["item"], record["result"], record["manifest"]
        metrics = ["—"] * 5
        if result:
            total = result["total"] - result["not_applicable"] - result["no_documents"]
            pairs = result["pairs"]
            metrics[0] = f"{pairs}/{total} ({pairs / total:.1%})" if total else "対象なし"
            if pairs:
                a, b = result["base"], result["candidate"]
                metrics[1] = f"{a:.2f} → {b:.2f} ({b - a:+.2f})"
                metrics[2] = f"{result['lower']:+.2f} ～ {result['upper']:+.2f}"
            for index, side in enumerate(("base", "candidate"), 3):
                if total == 0:
                    continue
                value = result["sides"][side]
                metrics[index] = (
                    f"{value['unanswered'] + value['generation_failed']}/{total}"
                    f" · {value['judge_failed']} · {value['p95_ms']:.0f} ms"
                )
        rows.append(
            [
                item["domain"],
                item["set_id"] + " / " + item["version"],
                item["metric"],
                "必須" if item["required"] else "参考",
                LABELS[record["status"]],
                REASONS[record["reason"]],
                f"{data['available'] / data['source']:.1%}" if data else "—",
                *metrics,
            ]
        )
    notice = (
        "<aside>復旧演習　／　架空のデータと模擬応答を使用。切替後の遅延を想定し、旧版への復旧を確認しました。</aside>"
        if drill
        else ""
    )
    phase = next(
        (
            EVENTS[e["kind"]]
            for e in reversed(history)
            if e["kind"] in ("approved", "rejected", "prepared", "switched", "restored")
        ),
        "未承認",
    )
    decision = LABELS[report["status"]]
    if phase != "未承認" and report["status"] == "pending":
        decision = "全必須条件を満たしました"
    public_only = all(r["item"]["domain"] == "public" for r in report["rows"] if r["item"]["required"])
    return (
        """<!doctype html><html lang="ja"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>共通LLM 評価台帳</title><style>
body{font:16px/1.6 system-ui;margin:4vw;background:#f6f8fc;color:#162e47}
aside{background:#e2f3ed;border-left:4px solid #137961;padding:1rem;margin:1rem 0}div{overflow:auto}table{border-collapse:collapse;width:100%;background:white}
td,th{padding:11px 10px;font-size:.875rem;white-space:nowrap;border-bottom:1px solid #d3dfe8;text-align:left}
p{font-size:.91rem}h2{font-size:1.2rem;margin-top:2.5rem}body{max-width:1500px;margin:4vw auto;padding:0 4vw}
div{border:1px solid #d3dfe8;border-radius:8px}
@media(max-width:750px){h1{line-height:1.35}td:first-child,th:first-child{position:sticky;left:0}td:first-child{background:white}}
th{background:#194158;color:white}h1{font-size:1.6rem}small{overflow-wrap:anywhere}
</style><body>共通LLM　／　本社評価台帳"""
        + notice
        + "<h1>"
        + escape(report["evaluation_id"])
        + (
            "　"
            + phase
            + "</h1><p>自動判定　"
            + decision
            + "　"
            + ("導入期の公開評価のみ。業務領域は未評価です。" if public_only else "")
            + "・".join(REASONS[k] for k in report["blocks"])
            + "</p>"
            + table(
                (
                    "領域",
                    "セット / 版",
                    "指標",
                    "区分",
                    "判定",
                    "根拠",
                    "取得率",
                    "有効対",
                    "現行 → 候補 (差)",
                    "差の区間",
                    "現行の稼働",
                    "候補の稼働",
                ),
                rows,
            )
            + "<p>得点はポイント。稼働欄は未回答と生成失敗の合計 / 全件数、採点失敗数、生成時間の95パーセンタイル。</p>"
            "<h2>承認・操作履歴</h2>"
            + table(
                ("時刻", "担当", "操作", "理由・参照番号"),
                [
                    (
                        e["time"],
                        e["actor"],
                        EVENTS.get(e["kind"], e["kind"]),
                        e["details"].get("reason", ""),
                    )
                    for e in history
                ],
            )
            + "<p><small>計画 "
            + report["plan_hash"]
            + "<br>結果 "
            + digest(report)
            + "</small></p></body></html>"
        )
    )


def project(report, client):
    require(report["status"] == "pending")
    experiment = client.get_experiment_by_name("common-evaluation")
    exp = experiment.experiment_id if experiment else client.create_experiment("common-evaluation")
    for row in report["rows"]:
        result = row["result"]
        if row["status"] != "pass":
            continue
        scope = digest(result)
        existing = client.search_runs([exp], filter_string=f"tags.scope = '{scope}'")
        if existing and existing[0].info.status == "FINISHED":
            continue
        tags = {k: result[k] for k in ("domain", "evaluation_id", "set_id", "version", "metric")}
        run = existing[0] if existing else client.create_run(exp, tags={**tags, "scope": scope})
        for k in ("total", "pairs", "critical", "base", "candidate", "lower", "upper"):
            client.log_metric(run.info.run_id, k, result[k])
        client.set_terminated(run.info.run_id)
