"""死活監視(blackbox exporter)の実施手順と障害の型の図解を docs/probe-guide.html に書き出す。
障害の型の応答コード・応答の中身・時系列は、試験用の環境で障害を再現して記録した物である。
時系列は docs/probe-trial-2026-11-04.json(Prometheus から取り出した 1 分ごとの値)から描く。
使い方: python3 docs/make_probe_guide.py [Grafana の画面の PNG]
"""
import base64, json, os, sys
from datetime import datetime, timedelta, timezone
from html import escape

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "probe-guide.html")
TRIAL = os.path.join(HERE, "probe-trial-2026-11-04.json")
JST = timezone(timedelta(hours=9))
FONT = "'Hiragino Sans','Noto Sans JP','Yu Gothic UI','Meiryo',sans-serif"
FG, MUT, LINE = "#1a1f33", "#545d7e", "#c9d0e3"
OK, NG, NA = "#1f9d55", "#d64545", "#e6e9f0"
BLUE, TEAL, GREY, AMBER = "#2764c9", "#0f7a6c", "#6b7280", "#b45309"


def tw(s, fs):
    return sum(fs * (0.34 if c == " " else 0.58) if ord(c) < 128 else fs for c in s)


def text(x, y, s, fs=12, fill=FG, weight=400, anchor="start"):
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-size="{fs}" fill="{fill}" font-weight="{weight}" '
            f'text-anchor="{anchor}">{escape(s)}</text>')


def rect(x, y, w, h, fill="#fff", stroke=LINE, sw=1, rx=6, dash=None):
    d = f' stroke-dasharray="{dash}"' if dash else ""
    return (f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{rx}" fill="{fill}" '
            f'stroke="{stroke}" stroke-width="{sw}"{d}></rect>')


def line(x1, y1, x2, y2, color=MUT, sw=1.6, dash=None, arrow=True):
    d = f' stroke-dasharray="{dash}"' if dash else ""
    m = ' marker-end="url(#ah)"' if arrow else ""
    return f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="{color}" stroke-width="{sw}"{d}{m}></line>'


def svg(w, h, body, label):
    defs = ('<defs><marker id="ah" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
            f'<path d="M 0 0 L 10 5 L 0 10 z" fill="{MUT}"></path></marker></defs>')
    return (f'<svg viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-label="{escape(label)}" '
            f'xmlns="http://www.w3.org/2000/svg" style="font-family:{FONT};max-width:100%;height:auto">{defs}{body}</svg>')


def node(x, y, w, h, title, sub, color, bad=False):
    out = [rect(x, y, w, h, fill="#fdecec" if bad else "#fff", stroke=NG if bad else color, sw=2 if bad else 1.3)]
    out.append(text(x + w / 2, y + h / 2 - (2 if sub else -4), title, 12.5, FG, 700, "middle"))
    if sub:
        out.append(text(x + w / 2, y + h / 2 + 14, sub, 10.5, MUT, 400, "middle"))
    if bad:
        cx, cy = x + w - 1, y - 1
        out.append(f'<circle cx="{cx}" cy="{cy}" r="11" fill="{NG}"></circle>')
        out.append(text(cx, cy + 5, "✕", 13, "#fff", 700, "middle"))
    return "".join(out)


# ------------------------------------------------------------------ 図 1: 仕組み
def fig_how():
    b = []
    b.append(node(16, 120, 150, 64, "Prometheus", "1 分に 1 回頼む", AMBER))
    b.append(node(220, 120, 170, 64, "blackbox exporter", "試験のリクエストを送る", AMBER))
    b.append(line(166, 152, 218, 152))
    b.append(text(192, 144, "依頼", 10.5, MUT, 400, "middle"))
    # 3 つの宛先
    rows = [
        (30, "gateway-health", "http_2xx: /health が 200 か", "比較用。可用性に数えない", [("ゲートウェイ", "/health/liveliness", BLUE)]),
        (130, "gateway-generate", "llm_generate: llm-std に 1 トークン", "可用性に数える", [("ゲートウェイ", "鍵・上限・振り分け", BLUE), ("vLLM", "生成", BLUE)]),
        (230, "dify-a", "dify_chat: 死活監視アプリに 1 問", "可用性に数える", [("Dify", "nginx・api・プラグイン", TEAL), ("ゲートウェイ", "鍵・上限・振り分け", BLUE), ("vLLM", "生成", BLUE)]),
    ]
    for y, name, how, note, chain in rows:
        b.append(line(390, 152, 440, y + 32, MUT, 1.2))
        b.append(rect(444, y, 236, 64, fill="#f7f8fc", stroke=LINE))
        b.append(text(456, y + 22, name, 12.5, FG, 700))
        b.append(text(456, y + 40, how, 10.5, MUT))
        b.append(text(456, y + 56, note, 10.5, OK if "数える" in note and "数えない" not in note else MUT, 700))
        x = 700
        for i, (t, s, c) in enumerate(chain):
            b.append(line(x - 20 if i == 0 else x - 20, y + 32, x, y + 32))
            b.append(node(x, y + 8, 150, 48, t, s, c))
            x += 170
    b.append(text(16, 330, "成功の条件: 応答コード 200、決めた時間(25 秒)以内、回答の項目(choices または answer)が本文にある。どれかが欠けると失敗として数える。", 11.5, FG))
    return svg(1220, 344, "".join(b), "死活監視の仕組み")


# ------------------------------------------------------------------ 図 2: 試験の時系列
WINDOWS = [  # (開始, 終了, 名前) 日本時間。試験の記録から
    ("20:41:38", "20:46:32", "①上流が接続を拒否"),
    ("20:46:32", "20:48:57", "②上流が応答しない"),
    ("20:49:02", "20:50:13", "③上限を超えた"),
    ("20:50:22", "20:50:46", "⑥ゲートウェイ停止"),
    ("20:50:56", "20:53:02", "⑦Dify の api 停止"),
]


def fig_timeline():
    if not os.path.exists(TRIAL):
        return "<p>(試験の時系列のデータが無い)</p>"
    lines = [json.loads(l) for l in open(TRIAL, encoding="utf-8") if l.strip()]
    succ, code = lines[0]["data"]["result"], lines[1]["data"]["result"]
    order = ["gateway-health", "gateway-generate", "dify-a"]
    S = {r["metric"]["instance"]: {int(t): v for t, v in r["values"]} for r in succ}
    C = {r["metric"]["instance"]: {int(t): v for t, v in r["values"]} for r in code}
    ts = sorted({t for d in S.values() for t in d})
    t0 = min(t for t in ts if datetime.fromtimestamp(t, JST).strftime("%H:%M") >= "20:39")
    ts = [t for t in ts if t >= t0]
    X0, CW, RH = 150, 34, 34
    Y0 = 14 + len(WINDOWS) * 20 + 10
    W = X0 + CW * len(ts) + 170
    b = []
    day = datetime.fromtimestamp(ts[0], JST).date()

    def xof(hms):
        h, m, s = map(int, hms.split(":"))
        t = datetime(day.year, day.month, day.day, h, m, s, tzinfo=JST).timestamp()
        return X0 + (t - ts[0]) / 60 * CW
    for i, (a, z, name) in enumerate(WINDOWS):
        xa, xz = xof(a), xof(z)
        y = 12 + i * 20
        b.append(rect(xa, y, max(xz - xa, 6), 15, fill="#fdecec", stroke=NG, sw=1, rx=3))
        lab_x = max(xz, xa + 6) + 6
        b.append(text(lab_x, y + 12, name, 10.5, NG, 700))
        b.append(line(xa, y + 15, xa, Y0, NG, 0.8, dash="2 3", arrow=False))
    for r, inst in enumerate(order):
        y = Y0 + r * RH
        b.append(text(X0 - 10, y + RH / 2 + 4, inst, 12, FG, 700, "end"))
        for i, t in enumerate(ts):
            v = S.get(inst, {}).get(t)
            c = C.get(inst, {}).get(t)
            col = NA if v is None else (OK if v == "1" else NG)
            b.append(rect(X0 + i * CW + 1, y + 2, CW - 2, RH - 6, fill=col, stroke="none", sw=0, rx=3))
            if v == "0" and c is not None:
                b.append(text(X0 + i * CW + CW / 2, y + RH / 2 + 3, str(int(float(c))), 10.5, "#fff", 700, "middle"))
    yb = Y0 + len(order) * RH
    for i, t in enumerate(ts):
        if i % 2 == 0:
            b.append(text(X0 + i * CW + CW / 2, yb + 14, datetime.fromtimestamp(t, JST).strftime("%H:%M"), 10, MUT, 400, "middle"))
    lx = X0
    for col, lab in ((OK, "成功"), (NG, "失敗(数字は応答コード。0 は応答なし)"), (NA, "記録なし(起動前)")):
        b.append(rect(lx, yb + 26, 14, 14, fill=col, stroke="none", sw=0, rx=3))
        b.append(text(lx + 20, yb + 37, lab, 11, FG))
        lx += 20 + tw(lab, 11) + 26
    return svg(W, yb + 48, "".join(b), "試験の時系列。1 分ごとの成否")


# ------------------------------------------------------------------ 障害の型
# (番号, 名前, 壊れた場所, /health, 生成, Dify, 所要時間の目安, 応答の中身(要点), 原因の読み方, 最初の対処)
PATTERNS = [
    ("0", "正常", None, "200", "200", "200", "生成 0.4 秒・Dify 0.1 秒",
     "回答の項目(choices・answer)がある", "-", "-"),
    ("①", "上流の vLLM が接続を拒否", "vllm", "200", "500", "400", "約 5 秒(再試行のあと失敗)",
     "ゲートウェイ: InternalServerError … Connection error。Dify: PluginInvokeError の中に同じ 500 が入る",
     "ゲートウェイは動いているが、その先の vLLM に接続できない。vLLM の停止・起動中・送り先の設定の誤り",
     "vLLM のコンテナと /health を見る。ゲートウェイの SERVE_CHAT_URL を確かめる"),
    ("②", "上流の vLLM が応答しない(固まった時と同じ見え方)", "vllm-hang", "200", "0", "0", "25 秒(上限まで待って打ち切り)",
     "応答が返らない(timed out)",
     "接続はできるが生成が返らない。モデルが固まった時の見え方と同じで、/health だけの監視では気付けない",
     "GPU の使用率が張り付いていないかを見る。固まっていれば vLLM のコンテナを docker restart"),
    ("③", "上限(rpm)を超えた", "gw-limit", "200", "429", "-", "即時",
     "Rate limit exceeded … Limit type: requests. Current limit: 10",
     "そのキーの毎分の要求数の上限に達した。死活監視のキーで手動の試験を重ねた時にも起きる",
     "キーの上限(rpm・tpm)と、同じキーを他で使っていないかを見る"),
    ("④", "鍵が無効(期限切れ・失効・打ち間違い)", "gw-auth", "200", "401", "401", "即時",
     "ゲートウェイ: Authentication Error, Invalid proxy server token。Dify: unauthorized: Access token is invalid",
     "ゲートウェイの仮想キー、または Dify のアプリの API キーが無効",
     "キーの有効期限を見る。死活監視のキーは期限なし(KEY_DURATION=none)で作る"),
    ("⑤", "鍵にその論理名の権限が無い・論理名が無い", "gw-auth", "200", "403", "-", "即時",
     "key not allowed to access model. This key can only access models=['llm-std']",
     "キーが使える論理名にその名前が無い。論理名の打ち間違いもこの形で返る(権限の確認が先に働くため)",
     "キーの models と、要求の model の名前を見比べる"),
    ("⑥", "ゲートウェイが止まっている", "gw-down", "0", "0", "400", "ほぼ 0 秒(すぐ失敗)",
     "死活監視: 接続できない。Dify: Server Unavailable Error … Failed to resolve 'litellm'",
     "ゲートウェイのコンテナが止まっている。/health まで失敗するのはこの型だけ",
     "scripts/stack.sh ps でゲートウェイの層を見て、起動し直す"),
    ("⑦", "Dify の api が止まっている(画面の入口は動いている)", "dify-api", "200", "200", "502", "即時",
     "nginx の 502 Bad Gateway",
     "Dify の入口(nginx)は動いているが、その奥の api に届かない。ゲートウェイ側の確認は成功のまま",
     "Dify の層の docker compose ps で api を見る。api を作り直した時は nginx も再起動する"),
]

CODE_TABLE = [
    ("0(所要時間ほぼ 0 秒)", "相手に接続できない", "宛先が止まっている、名前を引けない", "⑥"),
    ("0(所要時間 25 秒)", "応答が返らないまま打ち切り", "その先のモデルが固まっている", "②"),
    ("401", "鍵が無効", "キーの期限切れ・失効・打ち間違い", "④"),
    ("403", "鍵にその論理名の権限が無い", "キーの設定、論理名の打ち間違い", "⑤"),
    ("429", "上限を超えた", "毎分の要求数・トークン数の上限", "③"),
    ("500(ゲートウェイ)", "ゲートウェイの先で失敗", "vLLM に接続できない", "①"),
    ("400(Dify)", "Dify の奥で失敗", "本文に元の応答コードが入る。中身を読んで上の行に当てはめる", "①・⑥"),
    ("502(Dify)", "Dify の入口の奥に届かない", "Dify の api が止まっている", "⑦"),
]


def fig_pattern(where, h, g, d):
    """壊れた場所に ✕ を付けた経路の図と、3 つの確認の結果。"""
    b = []
    nodes = [("死活監視", "", AMBER, 0), ("Dify", "nginx・api", TEAL, 1), ("ゲートウェイ", "鍵・上限", BLUE, 2), ("vLLM", "生成", BLUE, 3)]
    bad = {"vllm": 3, "vllm-hang": 3, "gw-limit": 2, "gw-auth": 2, "gw-down": 2, "dify-api": 1}.get(where)
    x = 8
    for i, (t, s, c, k) in enumerate(nodes):
        if i:
            b.append(line(x - 22, 37, x - 2, 37, MUT, 1.4))
        b.append(node(x, 14, 96, 46, t, s, c, bad == k))
        x += 118
    chips = [("/health", h), ("生成", g), ("Dify", d)]
    cx = 8
    for name, v in chips:
        col = OK if v == "200" else (MUT if v == "-" else NG)
        lab = f"{name} {v}" if v != "-" else f"{name} 未計測"
        w = tw(lab, 11.5) + 18
        b.append(rect(cx, 72, w, 22, fill=col, stroke="none", sw=0, rx=11))
        b.append(text(cx + w / 2, 87, lab, 11.5, "#fff", 700, "middle"))
        cx += w + 8
    return svg(480, 102, "".join(b), "障害の型の経路")


CSS = """
:root { --fg:#1a1f33; --mut:#545d7e; --line:#c9d0e3; --th:#eef1f7; --bg:#ffffff; color-scheme: light; }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg); font-family:'Hiragino Sans','Noto Sans JP','Yu Gothic UI','Meiryo',sans-serif;
       font-size:15px; line-height:1.75; padding:24px max(16px, env(safe-area-inset-right)) 48px max(16px, env(safe-area-inset-left)); }
main { max-width:1260px; margin:0 auto; }
h1 { font-size:22px; margin:0 0 4px; }
h2 { font-size:17px; margin:34px 0 8px; padding-bottom:4px; border-bottom:2px solid #1a1f33; }
h3 { font-size:15px; margin:18px 0 6px; }
p { margin:6px 0 10px; max-width:72em; }
.sub { color:var(--mut); font-size:13.5px; margin:0 0 14px; }
.point { display:grid; grid-template-columns:repeat(auto-fit, minmax(260px, 1fr)); gap:10px; margin:12px 0; }
.point div { border:1px solid var(--line); border-radius:8px; padding:10px 12px; background:#fafbfd; font-size:14px; }
.point b { display:block; margin-bottom:2px; }
.scroll { overflow-x:auto; -webkit-overflow-scrolling:touch; border:1px solid var(--line); border-radius:8px; padding:8px; background:#fff; }
figure { margin:12px 0 4px; }
figcaption { font-size:13px; color:var(--mut); margin-top:6px; }
.tw { overflow-x:auto; }
table { border-collapse:collapse; width:100%; font-size:13.5px; line-height:1.6; }
th, td { border:1px solid var(--line); padding:6px 9px; text-align:left; vertical-align:top; }
thead th { background:var(--th); white-space:nowrap; }
td.nw { white-space:nowrap; }
code, pre { font-family:ui-monospace,'SFMono-Regular',Menlo,monospace; font-size:12.5px; }
code { background:#f2f4f9; padding:1px 4px; border-radius:4px; }
pre { background:#f4f6fa; border:1px solid var(--line); border-radius:8px; padding:10px 12px; overflow-x:auto; margin:6px 0 10px; }
ol.steps { padding-left:1.4em; }
ol.steps > li { margin:0 0 14px; }
ol.steps .why { color:var(--mut); font-size:13.5px; }
.cards { display:grid; grid-template-columns:repeat(auto-fit, minmax(480px, 1fr)); gap:12px; }
@media (max-width:560px) { .cards { grid-template-columns:1fr; } }
.card { border:1px solid var(--line); border-radius:10px; padding:10px 12px 12px; background:#fff; min-width:0; }
.card h3 { margin:0 0 6px; }
.card .dg { overflow-x:auto; }
.card dl { display:grid; grid-template-columns:7.5em 1fr; gap:3px 10px; margin:6px 0 0; font-size:13.5px; }
.card dt { color:var(--mut); }
.card dd { margin:0; }
.note { font-size:13px; color:var(--mut); }
img.shot { max-width:100%; height:auto; border:1px solid var(--line); border-radius:8px; }
"""


def main():
    shot = sys.argv[1] if len(sys.argv) > 1 else ""
    img = ""
    if shot and os.path.exists(shot):
        img = ('<figure><img class="shot" alt="Grafana の死活監視のダッシュボード" src="data:image/png;base64,'
               + base64.b64encode(open(shot, "rb").read()).decode() + '">'
               '<figcaption>図 3 試験の直後の Grafana の「死活監視(可用性)」の画面。上が可用性、中が 1 分ごとの成否、下が所要時間と最後の応答コード。可用性は試験の約 15 分のデータで計算しており、その間に障害を続けて起こしたため低い。所要時間の約 5 秒の段は①(再試行のあと失敗)、25 秒の山は②(上限まで待って打ち切り)である。</figcaption></figure>')
    cards = []
    for no, name, where, h, g, d, dur, msg, cause, act in PATTERNS:
        cards.append(f'<div class="card"><h3>{escape(no)} {escape(name)}</h3><div class="dg">{fig_pattern(where, h, g, d)}</div>'
                     f'<dl><dt>所要時間</dt><dd>{escape(dur)}</dd><dt>応答の中身</dt><dd>{escape(msg)}</dd>'
                     f'<dt>読み方</dt><dd>{escape(cause)}</dd><dt>最初の対処</dt><dd>{escape(act)}</dd></dl></div>')
    code_rows = "".join(f'<tr><td class="nw"><b>{escape(a)}</b></td><td>{escape(b)}</td><td>{escape(c)}</td><td class="nw">{escape(d)}</td></tr>' for a, b, c, d in CODE_TABLE)
    html = f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>死活監視の試験手順</title><style>{CSS}</style></head>
<body><main>
<h1>死活監視の試験手順と障害の型</h1>
<p class="sub">LLMOps スタック(可搬版)の監視の層に入れた死活監視の、実施手順と障害の見え方をまとめる。死活監視には blackbox exporter を使う。障害の型の応答コード・応答の中身・時系列は、試験用の環境で障害を再現して記録した物である。</p>

<div class="point">
  <div><b>生成まで確かめる</b>1 分に 1 回、ゲートウェイと Dify に 1 トークンだけ生成させる。/health の確認だけでは、モデルが固まった時に成功のままになる(②)。</div>
  <div><b>応答コードで壊れた場所が分かる</b>401・403・429 は鍵と上限、500 はゲートウェイの先、0 は止まっているか固まっている。所要時間と合わせて読む(4 章)。</div>
  <div><b>試験の結果</b>障害を起こしてから 1 分以内に失敗を記録し、3 分続いた時点で通知の状態(firing)になった。戻すと次の確認で成功に戻った。</div>
</div>

<h2>1. 仕組み</h2>
<figure><div class="scroll">{fig_how()}</div>
<figcaption>図 1 死活監視の仕組み。Prometheus が 1 分ごとに blackbox exporter に依頼し、blackbox exporter が利用者と同じ経路へ試験のリクエストを送る。</figcaption></figure>
<p>結果は Prometheus に残り、可用性(提供時間内の成功の割合)は規則で自動で計算する。計画停止の時間帯は月次の集計で除く。</p>

<h2>2. 実施手順</h2>
<p>コマンドはパッケージのルートで実行する。2〜4 は初回だけ行う。</p>
<ol class="steps">
<li><b>ゲートウェイを起動しておく</b><div class="why">死活監視の宛先になるため。</div>
<pre>scripts/stack.sh up gateway</pre></li>
<li><b>死活監視用のキーを作る</b><div class="why">利用者のキーと分け、利用量の集計から外す(タグ caller:probe)。期限を付けると、切れた時に死活監視が 401 で失敗するので期限なしにする。</div>
<pre>KEYS=probe KEY_DURATION=none backend/gateway/scripts/bootstrap-keys.sh monitoring</pre></li>
<li><b>Dify も監視する時は、死活監視用アプリを用意する</b><div class="why">ナレッジなし・最大 1 トークンのアプリにして、負荷と会話の記録を小さくする。利用者には公開しない。</div>
<pre># Dify の画面で front/dify/probe-app.yml を「DSL ファイルをインポート」で取り込み、アプリの API キーを発行する
# backend/monitoring/.env に次を書く
PROBE_DIFY_KEY=app-…(発行したキー)
PROBE_TARGETS=gateway-generate=llm_generate=http://litellm:4000/v1/chat/completions,gateway-health=http_2xx=http://litellm:4000/health/liveliness,dify-a=dify_chat=http://dify-nginx/v1/chat-messages
MONITORING_PROBE_FRONT=1      # 同じ機体の Dify の入口に届くよう、フロント網にも参加させる</pre></li>
<li><b>提供時間を決める</b><div class="why">可用性は提供時間内だけで数えるため。既定は平日 9 時〜18 時(日本時間)。</div>
<pre>SERVICE_HOURS=9-18
SERVICE_DAYS=1-5
PROBE_FAIL_FOR=3m             # この時間続けて失敗したら通知の状態にする</pre></li>
<li><b>監視の層を起動する</b><div class="why">宛先・規則・鍵のファイルを .env から作り直してから起動する。</div>
<pre>scripts/stack.sh up monitoring</pre></li>
<li><b>確かめる</b><div class="why">Grafana の「死活監視(可用性)」で、全部の確認が緑になること。Prometheus の Alerts で ProbeFailed が inactive であること。</div>
<pre># 1 回だけ手で試す(結果の probe_success が 1 なら成功)
docker exec llmops-monitoring-blackbox-1 wget -q -O - \\
  'http://127.0.0.1:9115/probe?module=llm_generate&amp;target=http://litellm:4000/v1/chat/completions' | grep '^probe_'</pre></li>
<li><b>障害を起こして検知を試す(試験用の環境だけ)</b><div class="why">本番では行わない。ゲートウェイは動かしたまま、生成の上流だけを存在しないポートに向ける。</div>
<pre>sed -i 's#^SERVE_CHAT_URL=.*#SERVE_CHAT_URL=http://host.docker.internal:8099/v1#' backend/gateway/.env
docker compose --env-file backend/gateway/.env -f backend/gateway/compose.yaml up -d litellm
# 期待: gateway-health は 200 のまま、gateway-generate は 500、dify-a は 400。3 分後に ProbeFailed が firing
# 戻す: SERVE_CHAT_URL を元の値にして、同じ up -d litellm を実行する</pre></li>
</ol>

<h2>3. 試験の時系列</h2>
<p>試験用の環境で、5 つの障害を順に起こした時の 1 分ごとの成否である。赤い帯が障害を起こしていた時間帯で、マスの数字は失敗した時の応答コードである。</p>
<figure><div class="scroll">{fig_timeline()}</div>
<figcaption>図 2 試験の時系列(2026-11-04、日本時間)。③は手動の試験で死活監視のキーの上限を使い切ったため、死活監視自身も 429 で失敗した。⑥は停止が 24 秒と短く、1 分間隔の生成の確認とは重ならなかった(Dify の確認は同じ時間帯に 400 で拾った)。各型の最初のマスが 0 なのは、設定を切り替えるためにゲートウェイを作り直していた瞬間に当たったためである。</figcaption></figure>
{img}

<h2>4. 障害の型と応答コードの読み方</h2>
<h3>4.1 応答コードから原因を読む</h3>
{f'<div class="tw"><table><thead><tr><th>応答コード</th><th>意味</th><th>疑う所</th><th>型</th></tr></thead><tbody>{code_rows}</tbody></table></div>'}
<p class="note">表 1 応答コードの読み方。0 は「応答が無い」で、所要時間がほぼ 0 秒なら相手が止まっている、上限の 25 秒なら固まっている、と読み分ける。Dify の 400 は Dify の奥で起きた失敗の包みで、本文に元の応答コードが入っている。</p>

<h3>4.2 障害の型ごとの見え方</h3>
<p>図の ✕ が壊れた場所、下の 3 つが各確認の結果(応答コード)である。</p>
<div class="cards">{''.join(cards)}</div>

<h2>5. 運用で気を付けること</h2>
<ul>
<li><b>/health だけの監視は使わない</b>: ②のように、モデルが固まっても /health は 200 を返す。可用性に数えるのは生成まで確かめる確認だけにする。</li>
<li><b>死活監視のキーで手動の試験をしない</b>: キーの上限(既定 毎分 10 回)を使い切ると、死活監視そのものが 429 で失敗し、可用性が下がって見える。</li>
<li><b>通知の宛先はまだ無い</b>: Prometheus は通知の状態を判定するだけである。知らせるには Grafana の通知の機能に宛先(メール・Webhook)を登録する。</li>
<li><b>1 分未満の停止は取りこぼしうる</b>: 確認は 1 分に 1 回なので、図 2 の⑥のように 24 秒の停止は記録されないことがある。可用性の誤差は 1 回の確認の幅(1 分)の範囲である。</li>
<li><b>Dify の会話の記録がたまる</b>: 死活監視用アプリには 1 日 1,440 件の会話がたまる。Langfuse のトレース連携は付けない。</li>
</ul>
</main></body></html>
"""
    open(OUT, "w", encoding="utf-8").write(html)
    print("書き出し", OUT, f"{len(html):,} 文字")


if __name__ == "__main__":
    main()
