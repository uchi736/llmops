"""LLMOps スタック(可搬版)の構成図を docs/architecture.html に書き出す。
図は SVG を手で組む。文字の幅を見積もり、箱からはみ出す時は止める(崩れた図を出さないため)。
白固定・単一 HTML(UTF-8 の宣言あり)。値はパッケージの実物(compose・.env.example)と合わせる。
使い方: python3 docs/make_architecture.py
"""
import os
from html import escape

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "architecture.html")
FONT = "'Hiragino Sans','Noto Sans JP','Yu Gothic UI','Meiryo',sans-serif"
FG, MUT, LINE, WHITE = "#1a1f33", "#545d7e", "#c9d0e3", "#ffffff"
BACK = ("#2764c9", "#eef3fc", "#dbe6f8")   # 共通の層: 枠, 下地, 層の見出し
FRONT = ("#0f7a6c", "#ecf7f4", "#d4eee8")  # フロント
GPU = "#b45309"
ARROW = "#3a4466"


def tw(s, fs):
    w = 0.0
    for ch in s:
        if ord(ch) < 128:
            w += fs * (0.34 if ch == " " else 0.58)
        else:
            w += fs * 1.0
    return w


def fit(label, s, fs, maxw):
    if tw(s, fs) > maxw:
        raise SystemExit(f"文字があふれる: {label}「{s}」 幅 {tw(s, fs):.0f} > {maxw:.0f}")


def text(x, y, s, fs=12, fill=FG, weight=400, anchor="start"):
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-size="{fs}" fill="{fill}" font-weight="{weight}" '
            f'text-anchor="{anchor}">{escape(s)}</text>')


def rect(x, y, w, h, fill=WHITE, stroke=LINE, sw=1, rx=6, dash=None):
    d = f' stroke-dasharray="{dash}"' if dash else ""
    return (f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{rx}" fill="{fill}" '
            f'stroke="{stroke}" stroke-width="{sw}"{d}></rect>')


def box(x, y, w, h, title, sub="", color=BACK, dash=None, fs=12.5):
    """部品の箱。題(太字)と副題(小さめ)を 1〜2 行。"""
    out = [rect(x, y, w, h, fill=WHITE, stroke=color[0], sw=1.2, rx=6, dash=dash)]
    subs = sub if isinstance(sub, list) else ([sub] if sub else [])
    fit(title, title, fs, w - 14)
    for s in subs:
        fit(title + " の副題", s, 10.5, w - 14)
    n = 1 + len(subs)
    top = y + h / 2 - (n * 14) / 2 + 11
    out.append(text(x + w / 2, top, title, fs, FG, 700, "middle"))
    for i, s in enumerate(subs):
        out.append(text(x + w / 2, top + 15 + i * 14, s, 10.5, MUT, 400, "middle"))
    return "".join(out)


def layer(x, y, w, h, path, desc, color, badge=None):
    """層の枠。左上にディレクトリ名、その右に中身。"""
    out = [rect(x, y, w, h, fill=color[1], stroke=color[0], sw=1, rx=8)]
    out.append(rect(x, y, w, 24, fill=color[2], stroke="none", sw=0, rx=8))
    out.append(rect(x, y + 12, w, 12, fill=color[2], stroke="none", sw=0, rx=0))
    fit(path, path + "  " + desc, 12, w - (90 if badge else 16))
    out.append(text(x + 10, y + 17, path, 12, color[0], 700))
    out.append(text(x + 14 + tw(path, 12), y + 17, desc, 11.5, FG, 400))
    if badge:
        bw = tw(badge, 11) + 14
        out.append(rect(x + w - bw - 8, y + 4, bw, 16, fill=GPU, stroke="none", sw=0, rx=8))
        out.append(text(x + w - bw / 2 - 8, y + 16, badge, 11, WHITE, 700, "middle"))
    return "".join(out)


def num(x, y, n):
    return (f'<circle cx="{x:.1f}" cy="{y:.1f}" r="9" fill="{ARROW}"></circle>'
            + text(x, y + 4, str(n), 11, WHITE, 700, "middle"))


def path(pts, n=None, at=0, dash=None, color=ARROW, npos=None):
    d = "M " + " L ".join(f"{px:.1f} {py:.1f}" for px, py in pts)
    da = f' stroke-dasharray="{dash}"' if dash else ""
    out = [f'<path d="{d}" fill="none" stroke="{color}" stroke-width="1.6"{da} marker-end="url(#ah)"></path>']
    if n is not None:
        (ax, ay), (bx, by) = pts[at], pts[at + 1]
        cx, cy = npos if npos else ((ax + bx) / 2, (ay + by) / 2)
        out.append(num(cx, cy, n))
    return "".join(out)


def svg(w, h, body, label):
    defs = (f'<defs><marker id="ah" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
            f'orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="{ARROW}"></path></marker></defs>')
    return (f'<svg viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-label="{escape(label)}" '
            f'xmlns="http://www.w3.org/2000/svg" style="font-family:{FONT};max-width:100%;height:auto">'
            f'{defs}{body}</svg>')


# ------------------------------------------------------------------ 図 1: 全体の構成
def fig_main():
    b = []
    W, H = 1280, 830
    # 利用者
    b.append(box(16, 100, 116, 60, "利用部門", "ブラウザ", color=(MUT, WHITE, WHITE)))
    # フロントの枠
    b.append(rect(150, 18, 542, 712, fill="#f7fbfa", stroke=FRONT[0], sw=1.6, rx=10, dash="7 4"))
    b.append(text(164, 40, "フロント(利用部門ごとに 1 式)", 14, FRONT[0], 700))
    b.append(text(678, 40, "共有網 llmops-front-a", 11, MUT, 400, "end"))
    # 共通の層の枠
    b.append(rect(728, 18, 536, 712, fill="#f6f8fd", stroke=BACK[0], sw=1.6, rx=10))
    b.append(text(742, 40, "共通の層(基盤の運用者)", 14, BACK[0], 700))
    b.append(text(1250, 40, "共有網 llmops-backend", 11, MUT, 400, "end"))

    # ── front/dify
    b.append(layer(165, 54, 512, 248, "front/dify", "Dify 1.17.1(上流の compose+重ね合わせ)", FRONT))
    b.append(box(180, 90, 122, 48, "nginx :80", "画面と API の入口", FRONT))
    b.append(box(312, 90, 128, 48, "web", "画面", FRONT))
    b.append(box(180, 160, 122, 48, "sandbox・agent", "コード実行", FRONT))
    b.append(box(312, 160, 128, 48, "ssrf_proxy", "外向きの通信を検査", FRONT))
    b.append(box(180, 232, 260, 52, "db_postgres・redis・weaviate", "内部網に閉じる", FRONT, dash="4 3"))
    b.append(box(455, 90, 205, 48, "plugin_daemon", "モデル提供元のプラグイン", FRONT))
    b.append(box(455, 160, 205, 48, "api :5001", "別名 dify-api", FRONT))
    b.append(box(455, 232, 205, 52, "worker", "ナレッジの取り込み・トレース送信", FRONT))

    # ── front/langfuse
    b.append(layer(165, 318, 512, 170, "front/langfuse", "Langfuse 3.225.9(記録・評価)", FRONT))
    b.append(box(180, 354, 260, 48, "langfuse-worker", "評価器の実行", FRONT))
    b.append(box(180, 420, 260, 52, "postgres・clickhouse・redis・minio", "内部網に閉じる", FRONT, dash="4 3"))
    b.append(box(455, 354, 205, 48, "langfuse-web :3000", "トレース・データセット・実験", FRONT))

    # ── front/jobs
    b.append(layer(165, 504, 512, 212, "front/jobs", "ジョブ(GPU なし)", FRONT))
    b.append(box(180, 540, 260, 52, "trigger(常駐、別名 jobs-trigger)", ["評価起動の受け口・grounding 採点"], FRONT))
    b.append(box(455, 540, 205, 52, "dify-eval(随時)", "データセットを Dify に流す", FRONT))
    b.append(box(180, 610, 128, 52, "optimize", "DSPy・GEPA", FRONT))
    b.append(box(318, 610, 122, 52, "optuna", "検索設定", FRONT))
    b.append(box(455, 610, 205, 52, "registry", "台帳の確認・昇格", FRONT))
    b.append(text(180, 690, "評価セット・データ・出力は EVALSET_DIR・DATA_DIR・OUT_DIR(パッケージの外)", 10.5, MUT))

    # ── backend/gateway
    b.append(layer(743, 54, 506, 206, "backend/gateway", "LiteLLM 1.92.0(ゲートウェイ)", BACK))
    b.append(box(758, 90, 224, 154, "litellm :4000",
                 ["論理名", "llm-std ・ llm-std-stg", "sys-judge", "sys-embed-ruri ・ sys-rerank", "キーはフロントごとのチーム"], BACK))
    b.append(box(1010, 90, 224, 66, "litellm-redis", ["上限(rpm・tpm)の計数", "内部網"], BACK, dash="4 3"))
    b.append(box(1010, 172, 224, 72, "litellm-db(postgres)", ["キー・チーム・利用記録", "要求と応答の本文は残さない"], BACK, dash="4 3"))

    # ── backend/serve
    b.append(layer(743, 276, 506, 196, "backend/serve", "vLLM(1 つずつ起動)", BACK, badge="GPU"))
    b.append(box(758, 312, 238, 62, "vllm-chat :8000", ["gemma-4-26B-A4B-it", "標準モデル・判定を兼ねる"], BACK))
    b.append(box(1010, 312, 224, 62, "vllm-judge :8013(任意)", ["判定モデルを分ける時"], BACK, dash="5 3"))
    b.append(box(758, 392, 238, 62, "vllm-embed :8003", ["ruri-v3-310m"], BACK))
    b.append(box(1010, 392, 224, 62, "vllm-rerank :8006", ["ruri-v3-reranker-310m"], BACK))

    # ── backend/ledger・monitoring
    b.append(layer(743, 488, 248, 150, "backend/ledger", "MLflow 3.3.2", BACK))
    b.append(box(758, 524, 218, 56, "mlflow :5000", ["台帳・昇格ゲートの別名"], BACK))
    b.append(text(758, 600, "champion のモデルが替わる時だけ", 10.5, MUT))
    b.append(text(758, 615, "gateway の .env を直して作り直す", 10.5, MUT))
    b.append(layer(1001, 488, 248, 150, "backend/monitoring", "", BACK))
    b.append(box(1016, 524, 100, 56, "grafana", [":3001"], BACK))
    b.append(box(1126, 524, 108, 56, "prometheus", [":9090"], BACK))
    b.append(text(1016, 600, "ダッシュボードはファイル配備", 10.5, MUT))

    # ── 道具: migrate
    b.append(rect(743, 654, 506, 62, fill=WHITE, stroke=MUT, sw=1, rx=8, dash="4 3"))
    b.append(text(758, 677, "migrate(移行元から移行先への引き継ぎの道具)", 12, FG, 700))
    b.append(text(758, 697, "LiteLLM の DB・MLflow の台帳・Langfuse の設定・Dify のアプリを移す", 10.5, MUT))

    # ── 流れ(番号は下の表と対応)
    b.append(path([(132, 130), (156, 130), (156, 114), (180, 114)], 1, at=0))               # 利用者 → nginx
    b.append(path([(660, 114), (758, 114)], 2))                                               # plugin → litellm
    b.append(path([(970, 244), (970, 312)], 3, npos=(970, 268)))                                               # litellm → vLLM
    b.append(path([(982, 207), (1010, 207)], 4))                                              # litellm → db
    b.append(path([(557, 284), (557, 354)], 5, npos=(557, 334)))                                               # api・worker → langfuse-web
    b.append(path([(677, 636), (708, 636), (708, 222), (758, 222)], 6, at=2))                 # jobs → litellm
    b.append(path([(677, 652), (722, 652), (722, 552), (758, 552)], 7, at=2))                 # jobs → mlflow
    b.append(path([(660, 566), (669, 566), (669, 184), (660, 184)], 8, at=1, npos=(669, 482)))                 # dify-eval → api
    b.append(path([(410, 488), (410, 540)], 9, npos=(410, 496)))                                               # Langfuse → trigger
    b.append(path([(600, 540), (600, 402)], 10))                                              # dify-eval → langfuse-web
    b.append(path([(1180, 524), (1180, 472)], 11, npos=(1180, 480)))                                            # prometheus → vLLM

    # 凡例
    lx, ly = 16, 760
    b.append(rect(lx, ly, 1248, 54, fill=WHITE, stroke=LINE, sw=1, rx=8))
    items = [
        ("solid", FRONT[0], "フロントの部品(利用部門が運用)"),
        ("solid", BACK[0], "共通の層の部品(基盤の運用者が運用)"),
        ("dash", MUT, "破線の箱: 層の内部網に閉じる部品・任意の部品"),
        ("gpu", GPU, "GPU を使う層"),
    ]
    x = lx + 16
    for kind, col, label in items:
        if kind == "gpu":
            b.append(rect(x, ly + 19, 30, 16, fill=GPU, stroke="none", sw=0, rx=8))
            b.append(text(x + 15, ly + 31, "GPU", 10, WHITE, 700, "middle"))
        else:
            b.append(rect(x, ly + 18, 30, 18, fill=WHITE, stroke=col, sw=1.4, rx=4, dash="4 3" if kind == "dash" else None))
        b.append(text(x + 38, ly + 32, label, 11.5, FG))
        x += 38 + tw(label, 11.5) + 34
    return svg(W, 822, "".join(b), "LLMOps スタックの構成。フロント 3 層と共通の層 4 層、番号つきの流れ")


# ------------------------------------------------------------------ 図 2: 配置の 2 つの形
def fig_place():
    b = []
    W, H = 1280, 300

    def machine(x, y, w, h, title):
        return rect(x, y, w, h, fill="#fbfcfe", stroke=FG, sw=1.4, rx=10) + text(x + 14, y + 22, title, 13, FG, 700)

    # (a) 同じ機体
    b.append(text(16, 22, "(a) 同じ機体に共通の層とフロントを置く(既定)", 13.5, FG, 700))
    b.append(machine(16, 36, 600, 250, "機体 1"))
    b.append(rect(32, 70, 270, 196, fill=FRONT[1], stroke=FRONT[0], sw=1.2, rx=8))
    b.append(text(44, 92, "フロント a", 12.5, FRONT[0], 700))
    b.append(box(44, 104, 246, 40, "Dify・Langfuse・ジョブ", "", FRONT))
    b.append(text(44, 166, "共有網 llmops-front-a", 11, MUT))
    b.append(text(44, 184, "BACKEND_SAME_HOST=1(既定)", 11, MUT))
    b.append(text(44, 202, "GATEWAY_URL=http://litellm:4000", 11, MUT))
    b.append(text(44, 220, "plugin_daemon・Langfuse・ジョブは", 11, MUT))
    b.append(text(44, 236, "llmops-backend 網にも参加する", 11, MUT))
    b.append(rect(330, 70, 270, 196, fill=BACK[1], stroke=BACK[0], sw=1.2, rx=8))
    b.append(text(342, 92, "共通の層", 12.5, BACK[0], 700))
    b.append(box(342, 104, 246, 40, "LiteLLM・MLflow・監視・vLLM", "", BACK))
    b.append(text(342, 166, "共有網 llmops-backend", 11, MUT))
    b.append(text(342, 184, "公開は 127.0.0.1 だけ(BIND_ADDR)", 11, MUT))
    b.append(path([(290, 124), (342, 124)]))
    b.append(text(316, 116, "網内", 10.5, MUT, 400, "middle"))

    # (b) 別の機体
    b.append(text(664, 22, "(b) フロントを別の機体に置く(利用部門ごとのサーバ)", 13.5, FG, 700))
    b.append(machine(664, 36, 280, 250, "機体 2(利用部門)"))
    b.append(rect(680, 70, 248, 196, fill=FRONT[1], stroke=FRONT[0], sw=1.2, rx=8))
    b.append(text(692, 92, "フロント b", 12.5, FRONT[0], 700))
    b.append(box(692, 104, 224, 40, "Dify・Langfuse・ジョブ", "", FRONT))
    b.append(text(692, 166, "BACKEND_SAME_HOST=0", 11, MUT))
    b.append(text(692, 184, "GATEWAY_URL=http://<機体 1>:4000", 11, MUT))
    b.append(text(692, 202, "MLFLOW_URI=http://<機体 1>:5000", 11, MUT))
    b.append(text(692, 220, "Dify の COMPOSE_FILE から", 11, MUT))
    b.append(text(692, 236, "compose.backend-net.yaml を外す", 11, MUT))
    b.append(machine(984, 36, 280, 250, "機体 1(共通の層)"))
    b.append(rect(1000, 70, 248, 196, fill=BACK[1], stroke=BACK[0], sw=1.2, rx=8))
    b.append(text(1012, 92, "共通の層", 12.5, BACK[0], 700))
    b.append(box(1012, 104, 224, 40, "LiteLLM・MLflow・監視・vLLM", "", BACK))
    b.append(text(1012, 166, "BIND_ADDR を機体のアドレスに開く", 11, MUT))
    b.append(text(1012, 184, "到達元はファイアウォールで限る", 11, MUT))
    b.append(text(1012, 202, "キーは scripts/stack.sh keys で", 11, MUT))
    b.append(text(1012, 220, "フロントごとに発行する", 11, MUT))
    b.append(path([(916, 124), (1012, 124)]))
    b.append(text(964, 116, "HTTP", 10.5, MUT, 400, "middle"))
    return svg(W, H, "".join(b), "配置の 2 つの形。同じ機体と別の機体")


FLOWS = [
    (1, "利用部門", "nginx(Dify)", "画面の操作とアプリの API", "front/dify"),
    (2, "plugin_daemon", "litellm", "論理名 llm-std 等とフロント用のキー(front-a-dify)でモデルを呼ぶ", "front/dify・backend/gateway"),
    (3, "litellm", "vLLM", "論理名を実体のモデルへ振り分ける(会話・判定・埋め込み・リランク)", "backend/gateway・backend/serve"),
    (4, "litellm", "litellm-db・redis", "上限の計数と利用記録(トークン数・所要時間・利用部門のタグ)。本文は残さない", "backend/gateway"),
    (5, "api・worker", "langfuse-web", "会話のトレース(本文はフロントの Langfuse にだけ残る)", "front/dify・front/langfuse"),
    (6, "optimize・registry ほか", "litellm", "最適化の生成と判定を論理名(llm-std・sys-judge)とジョブ用のキーで呼ぶ", "front/jobs・backend/gateway"),
    (7, "optimize・registry", "mlflow", "挑戦者の版の登録と昇格ゲート(champion の別名の付け替え)", "front/jobs・backend/ledger"),
    (8, "dify-eval", "api(dify-api:5001)", "Langfuse のデータセットの問題を Dify のアプリに流す", "front/jobs・front/dify"),
    (9, "Langfuse", "trigger", "Langfuse の画面の「リモート実験」から評価を起動する", "front/langfuse・front/jobs"),
    (10, "dify-eval・trigger", "langfuse-web", "実験の結果と採点の記録", "front/jobs・front/langfuse"),
    (11, "prometheus", "vLLM", "配信の指標(/metrics)を集める", "backend/monitoring・backend/serve"),
]

PORTS = [
    ("backend/serve", "vllm-chat・vllm-embed・vllm-rerank・vllm-judge", "8000・8003・8006・8013", "llmops-backend", "使う"),
    ("backend/gateway", "litellm(litellm-redis・litellm-db は内部網)", "4000", "llmops-backend", "使わない"),
    ("backend/ledger", "mlflow", "5000", "llmops-backend", "使わない"),
    ("backend/monitoring", "prometheus・grafana", "9090・3001", "llmops-backend", "使わない"),
    ("front/langfuse", "langfuse-web・langfuse-worker(DB 類は内部網)", "3000", "llmops-front-a", "使わない"),
    ("front/jobs", "trigger(常駐)、optimize・optuna・dify-eval・registry(随時)", "公開なし", "llmops-front-a", "使わない"),
    ("front/dify", "nginx・api・worker・plugin_daemon ほか(DB 類は内部網)", "80", "llmops-front-a", "使わない"),
]

STEPS = [
    ("scripts/stack.sh init", "各層の .env を作り(秘密は乱数、権限 600)、共有網を作る"),
    ("backend/serve/scripts/up-serial.sh", "vLLM を 1 つずつ起動し、/health を待ってから次へ進む"),
    ("scripts/stack.sh up backend", "ゲートウェイ・台帳・監視を起動する"),
    ("scripts/stack.sh keys front-a", "フロントのチームと仮想キーを作り、ジョブのキーを入れる"),
    ("scripts/stack.sh up front", "Langfuse・ジョブ・Dify の順に起動する"),
    ("scripts/stack.sh check", "各層の死活を確かめる"),
]


def table(head, rows, cls=""):
    h = "".join(f"<th>{escape(x)}</th>" for x in head)
    body = "".join("<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="tw"><table class="{cls}"><thead><tr>{h}</tr></thead><tbody>{body}</tbody></table></div>'


CSS = """
:root { --fg:#1a1f33; --mut:#545d7e; --line:#c9d0e3; --th:#eef1f7; --bg:#ffffff; color-scheme: light; }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg); font-family:'Hiragino Sans','Noto Sans JP','Yu Gothic UI','Meiryo',sans-serif;
       font-size:15px; line-height:1.75; padding:24px max(16px, env(safe-area-inset-right)) 48px max(16px, env(safe-area-inset-left)); }
main { max-width:1300px; margin:0 auto; }
h1 { font-size:22px; margin:0 0 4px; }
h2 { font-size:17px; margin:32px 0 8px; padding-bottom:4px; border-bottom:2px solid #1a1f33; }
p { margin:6px 0 10px; max-width:70em; }
.sub { color:var(--mut); font-size:13.5px; margin:0 0 16px; }
.point { display:grid; grid-template-columns:repeat(auto-fit, minmax(260px, 1fr)); gap:10px; margin:14px 0 6px; }
.point div { border:1px solid var(--line); border-radius:8px; padding:10px 12px; background:#fafbfd; font-size:14px; }
.point b { display:block; margin-bottom:2px; }
figure { margin:12px 0 4px; }
.scroll { overflow-x:auto; -webkit-overflow-scrolling:touch; border:1px solid var(--line); border-radius:8px; padding:8px; background:#fff; }
.scroll svg { min-width:980px; }
figcaption { font-size:13px; color:var(--mut); margin-top:6px; }
.tw { overflow-x:auto; }
table { border-collapse:collapse; width:100%; font-size:13.5px; line-height:1.6; }
th, td { border:1px solid var(--line); padding:6px 9px; text-align:left; vertical-align:top; }
thead th { background:var(--th); white-space:nowrap; }
table.flows td:first-child { text-align:center; white-space:nowrap; font-weight:700; }
table.ports td:last-child, table.ports td:first-child, table.ports td:nth-child(4) { white-space:nowrap; }
table.steps td:first-child { white-space:nowrap; font-weight:700; text-align:center; }
code { font-family:ui-monospace,'SFMono-Regular',Menlo,monospace; font-size:12.5px; background:#f2f4f9; padding:1px 4px; border-radius:4px; }
.note { font-size:13px; color:var(--mut); }
"""


def main():
    steps_rows = [(str(i + 1), c, d) for i, (c, d) in enumerate(STEPS)]
    html = f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>LLMOps スタック構成図</title><style>{CSS}</style></head>
<body><main>
<h1>LLMOps スタック(可搬版)の構成図</h1>
<p class="sub">パッケージの各層の部品・網・ポート・流れを示す。部品の名前とポートは compose と .env.example の既定値である。</p>

<div class="point">
  <div><b>層は 2 つに分かれる</b>共通の層(配信・ゲートウェイ・台帳・監視)は基盤の運用者が 1 式運用する。フロント(Dify・Langfuse・ジョブ)は利用部門ごとに 1 式立てる。</div>
  <div><b>最適化はフロントで回す</b>改善の材料(実運用の記録)と結果の登録先が、フロントごとの Langfuse にあるためである。判定モデルと GPU は共通の層が提供する。</div>
  <div><b>本文はフロントにだけ残る</b>ゲートウェイの DB には利用記録(トークン数・所要時間・利用部門のタグ)だけを残し、要求と応答の本文はフロントの Langfuse に置く。</div>
</div>

<h2>1. 全体の構成</h2>
<figure><div class="scroll">{fig_main()}</div>
<figcaption>図 1 全体の構成。番号は表 1 の流れに対応する。DB・Redis 類は各層の内部網に閉じ、他の層からは届かない。</figcaption></figure>

{table(["番号", "送り元", "送り先", "内容", "関係する層"], [(str(n), a, b, c, d) for n, a, b, c, d in FLOWS], "flows")}
<p class="note">表 1 図 1 の流れ</p>

<h2>2. 配置の形</h2>
<figure><div class="scroll">{fig_place()}</div>
<figcaption>図 2 配置の 2 つの形。(b) は利用部門ごとにフロントのサーバを置く形で、フロントは共通の層に HTTP で届く。</figcaption></figure>

<h2>3. 層と網とポート</h2>
{table(["層", "サービス", "ホストに公開する既定のポート", "参加する共有網", "GPU"], PORTS, "ports")}
<p class="note">表 2 層と網とポート。公開は既定で 127.0.0.1 に限る。ポートと網の名前は各層の .env で変えられる。</p>

<h2>4. 起動の順</h2>
{table(["順", "コマンド(パッケージのルートで実行)", "内容"], steps_rows, "steps")}
<p class="note">表 3 起動の順。既存の環境から引き継ぐ時は、LiteLLM の DB を 3 の前に取り込む。手順は migrate/README.md にある。</p>
</main></body></html>
"""
    open(OUT, "w", encoding="utf-8").write(html)
    print("書き出し", OUT, f"{len(html):,} 文字")


if __name__ == "__main__":
    main()
