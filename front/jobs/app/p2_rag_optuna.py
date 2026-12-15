#!/usr/bin/env python3
"""P2 Stage1: RAG検索の調整パラメータを Optuna で多目的最適化する(検索側の指標のみ=生成は回さない)。

勝った構成を RETRIEVAL に入れ、その上で DSPy の最適化(p0_flywheel.py、Stage2)を回す。

調整パラメータ:
  strategy   : チャンク戦略。--methods で検証する手法を選択式に指定する
               none         既存チャンク(コーパス corpus.jsonl)をそのまま検索単位にする
               general      各チャンクを「文書」と見なし、区切り文字→最大トークン数→重なり で再分割する(Dify 一般モード)
               parent_child 子チャンクで検索し、文脈には親(元文書 parent_tok=0、または段落単位の親)を渡す(Dify 親子モード)
               structure    構造単位(法令は条文、他は段落)で先に切り、長すぎる単位だけ再帰分割する(Dify 一般モードの区切り文字指定)
               semantic     文の埋め込みの類似度が落ちる所で切る(意味単位)。Dify では再現できないため外部前処理が前提
               ※ 元文書が手元に無いため、既存チャンクより細かい方向だけを探索する(結合はできない)
  size_tok 等: チャンク長は Dify と同じく埋め込みモデル(ruri)の**トークン数**で指定する(--unit chars で文字数に切替可)
  emb        : ruri-v3(vLLM の HTTP エンドポイントを使い、モデルを自前で読み込まない)。--emb bge で bge-m3 も選べる(EMBED_BGE に配信がある時)
  mode       : dense / bm25 / hybrid(RRF)
  use_rerank : ruri-v3-reranker(RERANK_EP)を通すか
  top_k      : rerank 前の候補数(rerank 時のみ意味を持つ)
  ctx_n      : 最終的にプロンプトへ入る本文の件数(parent_child では親の件数)

当たりの判定(チャンク長に依存しない規則):
  正解は「根拠の文(gold_span)」の文字範囲で持つ(評価セットの gold_span。無い時は source をそのまま使う)。
  文脈(ctx_n 件の本文を連結)が gold_span の trigram の tau(既定 0.5)以上を含めば当たり(recall)。
  参考値として、チャンク単位の規則(先頭300字の包含 / trigram Jaccard≥0.5)で正解チャンクの断片が文脈に入ったかも記録する(recall_chunk)。

目的(多目的): maximize recall / minimize 文脈コスト(ctx 文字数)
  mrr・ndcg・latency は補助メトリクスとして MLflow に記録。
Optuna 設計: 多目的 / チャンク構成ごとの index(埋め込み)キャッシュ / 逐次 / sqlite 永続+resume。

実行(ruri のトークナイザ tokenizer.json は環境変数 RURI_TOKENIZER のパスに置く。無ければ文字数/2.0 で近似する):
  docker compose run --rm optuna --qa /out/evalset/q300_spans.jsonl \
      --study rag-stage1-chunk-q300-tok --methods general,structure,semantic,parent_child,none --trials 100
"""
import argparse
import tracking
import hashlib
import json
import math
import os
import re
import time
import urllib.request
from collections import Counter, defaultdict

import numpy as np
import optuna

# ---- 埋め込みのエンドポイント(環境変数で指定する。既定値はコンテナ名の例、コンテナ内のポートは8000) ----
EMB_EP = {
    "bge":  (os.getenv("EMBED_BGE",  "http://vllm-embed-bge:8000/v1/embeddings"),  "BAAI/bge-m3", "", ""),
    "ruri": (os.getenv("EMBED_RURI", "http://vllm-embed-ruri:8000/v1/embeddings"), "cl-nagoya/ruri-v3-310m",
             "検索クエリ: ", "検索文書: "),
}
# リランカーは cl-nagoya/ruri-v3-reranker-310m(vLLM の /v1/rerank)
RERANK_EP = os.getenv("RERANK_EP", "http://vllm-reranker:8000/v1/rerank")
RERANK_MODEL = os.getenv("RERANK_MODEL", "cl-nagoya/ruri-v3-reranker-310m")
CORPUS = os.getenv("CORPUS", "/data/corpus.jsonl")
QA = os.getenv("DATA", "/data/qa_rag.jsonl")
OUT_DIR = str(tracking.workspace())
CACHE = os.path.join(OUT_DIR, "cache")
# 埋め込み・リランカーへの入力は字数で切らない。日本語は 1 トークン≒1.9 字なので、字数で切ると
# (例 900 字 ≒ 470 トークン)チャンクの後半が落ちる。
# 配信の上限(ruri の埋め込み・リランカーとも 8192)を超える入力だけ、配信側でトークン数で切る。
TRUNC_CHARS = int(os.getenv("TRUNC_CHARS", "0"))          # 0 = 字数で切らない(900 の時はキャッシュ名を接尾辞なしにする)
TRUNC_TOKENS = int(os.getenv("TRUNC_TOKENS", "8192"))     # vLLM の truncate_prompt_tokens(配信の max_model_len 以下)


def _cut(s):
    return s[:TRUNC_CHARS] if TRUNC_CHARS > 0 else s
RURI_TOKENIZER = os.getenv("RURI_TOKENIZER", "/ruri-tok/tokenizer.json")
ALL_METHODS = ["none", "general", "parent_child", "structure", "semantic"]


def http_json(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.load(r)


def embed(emb_key, texts, is_query):
    ep, model, qpfx, dpfx = EMB_EP[emb_key]
    pfx = qpfx if is_query else dpfx
    vecs = []
    for i in range(0, len(texts), 32):
        batch = [pfx + _cut(t) for t in texts[i:i + 32]]
        d = http_json(ep, {"model": model, "input": batch, "truncate_prompt_tokens": TRUNC_TOKENS})
        vecs += [e["embedding"] for e in d["data"]]
    v = np.asarray(vecs, dtype=np.float32)
    return v / np.clip(np.linalg.norm(v, axis=1, keepdims=True), 1e-9, None)


def _texts_hash(texts):
    return hashlib.md5("\x1e".join(texts).encode()).hexdigest()[:12]


def units_emb_cached(emb_key, texts, tag):
    """検索単位(または文)の埋め込みをディスクに保存する(キー=構成タグ+本文のハッシュ)。"""
    os.makedirs(CACHE, exist_ok=True)
    if tag == "none" and TRUNC_CHARS == 900:
        legacy = os.path.join(CACHE, f"corpus_{emb_key}_{len(texts)}.npy")   # 接尾辞なしのキャッシュ名(900 字で切った埋め込み)
        if os.path.exists(legacy):
            return np.load(legacy)
    # 切り詰め方が違えば埋め込みも違うので、保存の名前に含める(接尾辞なしの名前は 900 字で切ったもの)
    trunc = "" if TRUNC_CHARS == 900 else f"_c{TRUNC_CHARS}t{TRUNC_TOKENS}"
    p = os.path.join(CACHE, f"units_{emb_key}_{tag}_{len(texts)}_{_texts_hash(texts)}{trunc}.npy")
    if os.path.exists(p):
        return np.load(p)
    print(f"[index] {emb_key} {tag}: {len(texts)}件を埋め込み(初回のみ・以後キャッシュ)")
    v = embed(emb_key, texts, is_query=False)
    np.save(p, v)
    return v


# ---- 長さの測り方(Dify と同じく埋め込みモデルのトークン数。トークナイザが無ければ文字数で代用) ----
_TOK = None


def _tokenizer():
    global _TOK
    if _TOK is None:
        try:
            from tokenizers import Tokenizer
            _TOK = Tokenizer.from_file(RURI_TOKENIZER)
            print(f"[tok] ruri tokenizer: {RURI_TOKENIZER}")
        except Exception as e:
            print(f"[tok] tokenizer unavailable ({type(e).__name__}: {e}) → 文字数/2.0 で近似する")
            _TOK = False
    return _TOK


def tok_lens(texts):
    """各テキストのトークン数(特殊トークン抜き)。"""
    tok = _tokenizer()
    if tok:
        return [len(e.ids) for e in tok.encode_batch(list(texts), add_special_tokens=False)]
    return [max(1, round(len(t) / 2.0)) for t in texts]


def char_lens(texts):
    return [len(t) for t in texts]


LEN = tok_lens   # --unit で切替


# ---- BM25(文字 2・3-gram) ----
def char_ngrams(s, ns=(2, 3)):
    s = re.sub(r"\s+", "", s).lower()
    return [s[i:i + n] for n in ns for i in range(len(s) - n + 1)]


class BM25:
    def __init__(self, corpus_texts, k1=1.5, b=0.75):
        self.k1, self.b = k1, b
        self.N = len(corpus_texts)
        grams = [Counter(char_ngrams(t)) for t in corpus_texts]
        self.doc_len = [sum(c.values()) for c in grams]
        self.avgdl = sum(self.doc_len) / max(1, self.N)
        self.inverted = defaultdict(dict)
        for di, c in enumerate(grams):
            for g, tf in c.items():
                self.inverted[g][di] = tf
        self.idf = {g: math.log(1 + (self.N - len(p) + 0.5) / (len(p) + 0.5))
                    for g, p in self.inverted.items()}

    def scores(self, query):
        sc = defaultdict(float)
        for g in set(char_ngrams(query)):
            if g not in self.inverted:
                continue
            idf = self.idf[g]
            for di, tf in self.inverted[g].items():
                denom = tf + self.k1 * (1 - self.b + self.b * self.doc_len[di] / self.avgdl)
                sc[di] += idf * tf * (self.k1 + 1) / denom
        return sc


# ---- 再帰分割(Dify 1.13.3 の FixedRecursiveCharacterTextSplitter を模倣) ----
# Dify は区切り文字の優先順 ["\n\n", "\n", "。", ". ", " ", ""] で再帰的に分割し、区切り文字は前の断片に残す。
# 長さは埋め込みモデルのトークン数(LEN)。重なりは末尾の断片を次のチャンクへ引き継いで作る。
SEPARATORS = ["\n\n", "\n", "。", ". ", " ", ""]


def _split_keep(text, sep):
    if sep == "":
        return list(text)
    parts = text.split(sep)
    out = [p + sep for p in parts[:-1]]
    if parts[-1]:
        out.append(parts[-1])
    return [p for p in out if p]


def _merge(pieces, lens, size, overlap):
    """size 以下の断片を順に詰めてチャンクにする。次のチャンクには末尾 overlap 分の断片を引き継ぐ。"""
    chunks, cur, cur_lens, cur_len = [], [], [], 0
    for p, L in zip(pieces, lens):
        if cur and cur_len + L > size:
            chunks.append("".join(cur))
            while cur and (cur_len > overlap or cur_len + L > size):
                cur_len -= cur_lens[0]
                cur.pop(0)
                cur_lens.pop(0)
        cur.append(p)
        cur_lens.append(L)
        cur_len += L
    if cur:
        chunks.append("".join(cur))
    return [c for c in chunks if c.strip()]


def recursive_split(text, size, overlap=0, separators=SEPARATORS):
    overlap = min(int(overlap), int(size) // 2)
    if not text.strip():
        return []
    if LEN([text])[0] <= size:
        return [text]
    sep, rest = "", []
    for i, s in enumerate(separators):
        if s == "" or s in text:
            sep, rest = s, separators[i + 1:]
            break
    raw = _split_keep(text, sep)
    raw_lens = LEN(raw)
    pieces, plens = [], []
    for p, l in zip(raw, raw_lens):
        if l <= size:
            pieces.append(p)
            plens.append(l)
        elif rest:
            sub = recursive_split(p, size, overlap, rest)
            pieces += sub
            plens += LEN(sub)
        else:
            step = max(1, int(len(p) * size / max(l, 1) * 0.9))     # 区切りが無い長文は文字数で等分
            sub = [p[i:i + step] for i in range(0, len(p), step)]
            pieces += sub
            plens += LEN(sub)
    return _merge(pieces, plens, size, overlap)


def cap_units(units, size):
    """構造単位・意味単位のうち size を超えるものだけ再帰分割する(Dify の区切り文字指定と同じ動き)。"""
    out = []
    for u, l in zip(units, LEN(units)):
        out += [u] if l <= size else recursive_split(u, size, 0)
    return [u for u in out if u.strip()]


def merge_small(units, size):
    """隣り合う小さな単位を size まで詰める(Dify には無い。外部前処理で再現する前提)。"""
    return _merge(units, LEN(units), size, 0)


# ---- 構造単位: 法令は条文(直前の括弧見出し行を含む)、他は段落 ----
ART_RE = re.compile(r"(?m)^(?:\([^)\n]{1,30}\)\n)?第[一二三四五六七八九十百千]+条(?:の[一二三四五六七八九十]+)?")


def structure_units(doc):
    starts = [m.start() for m in ART_RE.finditer(doc)]
    if len(starts) >= 2 or (starts and starts[0] > 0):
        cuts = sorted(set([0] + starts))
        units = [doc[a:b] for a, b in zip(cuts, cuts[1:] + [len(doc)])]
    elif "\n\n" in doc:
        units = doc.split("\n\n")
    elif "\n" in doc:
        units = [u + "\n" for u in doc.split("\n")]
    else:
        units = [doc]
    return [u for u in units if u.strip()]


# ---- 意味単位: 文に分け、隣の文との埋め込み類似度が落ちる所で切る(LangChain SemanticChunker の percentile 方式) ----
SENT_RE = re.compile(r"(?<=[。．！？!?])|(?<=\n)")


def sentences(doc):
    return [s for s in SENT_RE.split(doc) if s and s.strip()]


class SentenceBank:
    """全文書の文とその埋め込みを 1 回だけ作り、意味単位の構成が変わっても使い回す。"""

    def __init__(self, docs, emb_key):
        self.doc_sents = [sentences(d) or [d] for d in docs]
        flat = [s for ss in self.doc_sents for s in ss]
        self.vecs = units_emb_cached(emb_key, flat, "sentences")
        self.offsets = np.cumsum([0] + [len(ss) for ss in self.doc_sents])
        print(f"[sem] sentences={len(flat)} (per doc median {np.median([len(ss) for ss in self.doc_sents]):.0f})")

    def units(self, di, pct):
        ss = self.doc_sents[di]
        if len(ss) <= 2:
            return ["".join(ss)]
        v = self.vecs[self.offsets[di]:self.offsets[di + 1]]
        dist = 1.0 - np.sum(v[:-1] * v[1:], axis=1)
        thr = np.percentile(dist, pct)
        out, cur = [], [ss[0]]
        for i, d in enumerate(dist):
            if d > thr:
                out.append("".join(cur))
                cur = []
            cur.append(ss[i + 1])
        out.append("".join(cur))
        return [u for u in out if u.strip()]


def chunk_cfg(cfg):
    """探索パラメータ(Optuna の名前)から、チャンク構成の辞書を作る。無指定は none(既存チャンクのまま)。
    文字数指定(size / child_size / parent)の cfg も受け付ける(unit=chars)。"""
    strat = cfg.get("strategy", "none")
    unit = cfg.get("unit") or ("chars" if any(k in cfg for k in ("size", "child_size")) else "tokens")
    if strat == "parent_child":
        size = cfg.get("child_tok", cfg.get("child_size", 0))
        parent = cfg.get("parent_tok", cfg.get("parent", 0))
    else:
        size = cfg.get("size_tok", cfg.get("size", 0))
        parent = 0
    return {"strategy": strat, "unit": unit, "size": int(size or 0),
            "overlap": int(cfg.get("overlap_tok", cfg.get("overlap", 0)) or 0) if strat == "general" else 0,
            "parent": int(parent or 0),
            "merge": bool(cfg.get("merge", False)) if strat == "structure" else False,
            "pct": int(cfg.get("sem_pct", 0) or 0) if strat == "semantic" else 0}


def chunk_key(cs):
    if cs["strategy"] == "none":
        return "none"
    u = "t" if cs["unit"] == "tokens" else "c"
    return (f"{cs['strategy']}_{u}{cs['size']}_o{cs['overlap']}_p{cs['parent']}"
            f"{'_m' if cs['merge'] else ''}{'_q' + str(cs['pct']) if cs['pct'] else ''}")


def build_units(docs, cs, bank=None):
    """検索単位(units)、各単位が文脈として渡す本文の id(unit_ctx)、文脈本文(ctx_texts)を作る。"""
    strat = cs["strategy"]
    if strat == "none":
        return list(docs), list(range(len(docs))), list(docs)
    units, unit_ctx, ctx_texts = [], [], []

    def add_flat(chunks):
        for c in chunks:
            units.append(c)
            unit_ctx.append(len(ctx_texts))
            ctx_texts.append(c)

    for di, doc in enumerate(docs):
        if strat == "general":
            add_flat(recursive_split(doc, cs["size"], cs["overlap"]))
        elif strat == "structure":
            us = structure_units(doc)
            add_flat(cap_units(merge_small(us, cs["size"]) if cs["merge"] else us, cs["size"]))
        elif strat == "semantic":
            add_flat(cap_units(bank.units(di, cs["pct"]), cs["size"]))
        elif strat == "parent_child":
            parents = [doc] if cs["parent"] == 0 else recursive_split(doc, cs["parent"], 0)
            for ptxt in parents:
                pid = len(ctx_texts)
                ctx_texts.append(ptxt)
                for c in recursive_split(ptxt, cs["size"], 0) or [ptxt]:
                    units.append(c)
                    unit_ctx.append(pid)
        else:
            raise ValueError(f"unknown strategy: {strat}")
    return units, unit_ctx, ctx_texts


class Index:
    """チャンク構成1つ分の検索インデックス(本文・BM25・埋め込み)。構成ごとに1回だけ作る。"""

    def __init__(self, docs, cs, emb_key, bank=None):
        self.cs, self.key = cs, chunk_key(cs)
        t0 = time.time()
        self.units, self.unit_ctx, self.ctx_texts = build_units(docs, cs, bank)
        self.bm25 = BM25(self.units)
        self.C = units_emb_cached(emb_key, self.units, self.key)
        self.unit_chars = float(np.median([len(u) for u in self.units]))
        self.unit_tokens = float(np.median(tok_lens(self.units)))
        print(f"[index] {self.key}: units={len(self.units)} ctx_texts={len(self.ctx_texts)} "
              f"unit中央値={self.unit_chars:.0f}字/{self.unit_tokens:.0f}tok ({time.time() - t0:.0f}s)")


_INDEX = {}
_BANK = {}


def get_index(docs, cs, emb_key):
    k = (chunk_key(cs), emb_key)
    if k not in _INDEX:
        bank = None
        if cs["strategy"] == "semantic":
            if emb_key not in _BANK:
                _BANK[emb_key] = SentenceBank(docs, emb_key)
            bank = _BANK[emb_key]
        _INDEX[k] = Index(docs, cs, emb_key, bank)
    return _INDEX[k]


# ---- gold対応 ----
def recall_norm(s):
    return re.sub(r"\s+", "", s)


def trigrams(s):
    s = recall_norm(s)
    return {s[i:i + 3] for i in range(len(s) - 2)} if len(s) >= 3 else ({s} if s else set())


def span_cov(span_tri, texts):
    """gold_span の trigram のうち、文脈(複数本文の連結)に含まれる割合。"""
    if not span_tri:
        return 0.0
    u = set()
    for t in texts:
        u |= trigrams(t)
    return len(span_tri & u) / len(span_tri)


def legacy_hit(text, source_text):
    """チャンク単位の規則: 先頭300字の包含、または trigram Jaccard≥0.5。"""
    sn, dn = recall_norm(source_text), recall_norm(text)
    if sn[:300] in dn or dn[:300] in sn:
        return True
    st, dt = trigrams(source_text), trigrams(text)
    return bool(st) and len(st & dt) / len(st | dt) >= 0.5


def rerank(query, docs):
    d = http_json(RERANK_EP, {"model": RERANK_MODEL, "query": _cut(query),
                              "documents": [_cut(t) for t in docs], "truncate_prompt_tokens": TRUNC_TOKENS})
    order = sorted(d["results"], key=lambda x: -x["relevance_score"])
    return [r["index"] for r in order]


def _candidates(question, sims_row, bm25, mode, top_k, pool=50):
    """1クエリ分の候補 unit index を返す(dense/bm25/hybrid-RRF共通ロジック)。"""
    dense_ranked = list(np.argsort(-sims_row)[:pool])
    if mode == "dense":
        return dense_ranked[:top_k]
    if mode == "bm25":
        bs = bm25.scores(question)
        cand = [di for di, _ in sorted(bs.items(), key=lambda x: -x[1])[:top_k]]
        cand += [i for i in dense_ranked if i not in cand][:top_k - len(cand)]
        return cand
    bs = bm25.scores(question)
    bm_ranked = [di for di, _ in sorted(bs.items(), key=lambda x: -x[1])[:pool]]
    fused = defaultdict(float)
    for r, di in enumerate(dense_ranked):
        fused[di] += 1.0 / (61 + r)
    for r, di in enumerate(bm_ranked):
        fused[di] += 1.0 / (61 + r)
    return [di for di, _ in sorted(fused.items(), key=lambda x: -x[1])[:top_k]]


def ctx_ids_for_query(ix, question, sims_row, cfg):
    """候補 unit → rerank → 文脈 id に写して重複を除き、ctx_n 件まで返す(親子では親を1回だけ渡す)。"""
    cand = _candidates(question, sims_row, ix.bm25, cfg["mode"], int(cfg["top_k"]))
    if cfg.get("use_rerank"):
        order = rerank(question, [ix.units[i] for i in cand])
        cand = [cand[j] for j in order]
    ids = []
    for ui in cand:
        cid = ix.unit_ctx[int(ui)]
        if cid not in ids:
            ids.append(cid)
        if len(ids) >= int(cfg["ctx_n"]):
            break
    return ids


def load_corpus(path=None):
    return [json.loads(l)["text"] for l in open(path or CORPUS, encoding="utf-8") if l.strip()]


def load_qa(path=None):
    """question/gold/source(根拠の抜粋)の形式と、gold_span 付きの形式の両方を読む。"""
    items = [json.loads(l) for l in open(path or QA, encoding="utf-8") if l.strip()]
    n_span = 0
    for d in items:
        d["_span"] = d.get("gold_span") or d["source"]
        n_span += bool(d.get("gold_span"))
    return items, n_span


def retrieve_ctx(cfg, questions):
    """Stage2用: 検索config(Optuna のパレート解から選んだもの)で検索し、各質問の文脈本文 list を返す。
    cfg例: {"emb":"ruri","mode":"hybrid","use_rerank":true,"top_k":20,"ctx_n":6,
            "strategy":"general","size_tok":192,"overlap_tok":16}   ※ strategy 無指定は none(既存チャンクのまま)"""
    emb_key = cfg.get("emb", "ruri")
    ix = get_index(load_corpus(), chunk_cfg(cfg), emb_key)
    Q = embed(emb_key, questions, is_query=True)
    sims = Q @ ix.C.T
    cfg = dict(cfg)
    cfg.setdefault("top_k", cfg["ctx_n"])
    return [[ix.ctx_texts[c] for c in ctx_ids_for_query(ix, q, sims[qi], cfg)]
            for qi, q in enumerate(questions)]


def main():
    global LEN
    import random

    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=60)
    ap.add_argument("--study", default="rag-stage1-chunk")
    ap.add_argument("--storage", default=f"sqlite:///{OUT_DIR}/optuna.db")
    ap.add_argument("--qa", default=QA, help="評価セット(question/gold/source の形式、または gold_span 付きの形式)")
    ap.add_argument("--corpus", default=CORPUS)
    ap.add_argument("--emb", default="ruri", choices=list(EMB_EP))
    ap.add_argument("--methods", default=",".join(ALL_METHODS),
                    help=f"検証するチャンク手法をカンマ区切りで指定: {','.join(ALL_METHODS)}")
    ap.add_argument("--unit", default="tokens", choices=["tokens", "chars"], help="チャンク長の単位(既定: ruri トークン)")
    ap.add_argument("--tau", type=float, default=0.5, help="当たり判定: gold_span の trigram 被覆率の下限")
    ap.add_argument("--seed", type=int, default=0, help="tune/holdout 分割の乱数シード")
    ap.add_argument("--mlflow-experiment", default="llmops-bench-p2-rag")
    ap.add_argument("--no-mlflow", action="store_true")
    args = ap.parse_args()
    os.makedirs(OUT_DIR, mode=0o700, exist_ok=True)
    if not args.storage.startswith("sqlite:///") or not os.path.realpath(
            args.storage[10:]).startswith(OUT_DIR + os.sep):
        ap.error("storage must be an SQLite file in the app directory")
    if "/" in args.study:
        ap.error("invalid study name")

    methods = [m.strip() for m in args.methods.split(",") if m.strip()]
    bad = [m for m in methods if m not in ALL_METHODS]
    if bad or not methods:
        raise SystemExit(f"--methods に不明な手法: {bad}。使えるのは {ALL_METHODS}")
    if args.unit == "chars":
        LEN = char_lens
    else:
        _tokenizer()

    docs = load_corpus(args.corpus)
    items, n_span = load_qa(args.qa)
    questions = [d["question"] for d in items]
    sources = [d["source"] for d in items]
    span_tri = [trigrams(d["_span"]) for d in items]

    # チューニング用/報告用の分離(リーク防止)。seed-0 分割は flywheel と同一:
    # shuffle後の先頭 1/3 = holdout(検索チューニングに見せない)
    order = list(range(len(questions)))
    random.Random(args.seed).shuffle(order)
    n_hold = max(8, len(order) // 3)
    HOLD_IDX, TUNE_IDX = order[:n_hold], order[n_hold:]
    print(f"[data] docs={len(docs)} queries={len(questions)} (tune={len(TUNE_IDX)} / holdout={len(HOLD_IDX)}) "
          f"gold_span付き={n_span} tau={args.tau} methods={methods} unit={args.unit}")
    if n_span == 0 and float(np.median([len(s) for s in sources])) > 600:
        print("[warn] gold_span が無く source が長い(チャンク全体)。チャンク長に有利不利が出るため gold_span 付きの評価セットを使うこと")

    qcache = {}   # emb_key -> query行列(1回だけembed)

    mlflow = None
    if not args.no_mlflow:
        import mlflow as _mlflow
        mlflow = _mlflow
        tracking.configure(mlflow, args.mlflow_experiment)

    def eval_config(cfg, idxs):
        """検索configを指定クエリ集合で評価(objectiveとholdout再採点で共通)。"""
        ix = get_index(docs, chunk_cfg(cfg), cfg["emb"])
        if cfg["emb"] not in qcache:
            qcache[cfg["emb"]] = embed(cfg["emb"], questions, is_query=True)
        Q = qcache[cfg["emb"]][idxs]
        sims = Q @ ix.C.T
        t0 = time.time()
        hits, ranks, chunk_hits, ctx_chars, n_ctx = [], [], [], [], []
        for row, qi in enumerate(idxs):
            ids = ctx_ids_for_query(ix, questions[qi], sims[row], cfg)
            texts = [ix.ctx_texts[c] for c in ids]
            st = span_tri[qi]
            hits.append(span_cov(st, texts) >= args.tau)
            rank = next((r for r, t in enumerate(texts, 1)
                         if st and len(st & trigrams(t)) / len(st) >= args.tau), None)
            ranks.append(rank)
            chunk_hits.append(any(legacy_hit(t, sources[qi]) for t in texts))
            ctx_chars.append(sum(len(t) for t in texts))
            n_ctx.append(len(texts))
        n = len(idxs)
        return {"recall": sum(hits) / n,
                "recall_chunk": sum(chunk_hits) / n,
                "mrr": sum(1.0 / r for r in ranks if r) / n,
                "ndcg": sum(1.0 / math.log2(r + 1) for r in ranks if r) / n,
                "ctx_chars": float(np.mean(ctx_chars)),
                "n_ctx": float(np.mean(n_ctx)),
                "n_units": float(len(ix.units)),
                "unit_chars": ix.unit_chars,
                "unit_tokens": ix.unit_tokens,
                "latency_s": time.time() - t0}

    # 参照値: 既存チャンク・dense・rerank なし・3件の構成
    base = {"emb": args.emb, "strategy": "none", "mode": "dense", "use_rerank": False, "ctx_n": 3, "top_k": 3}
    bt, bh = eval_config(base, TUNE_IDX), eval_config(base, HOLD_IDX)
    print(f"[baseline] none/dense/ctx3  tune: recall={bt['recall']:.3f} chunk={bt['recall_chunk']:.3f}/{bt['ctx_chars']:.0f}字"
          f"  holdout: recall={bh['recall']:.3f} chunk={bh['recall_chunk']:.3f}/{bh['ctx_chars']:.0f}字")

    # チャンク長の候補(単位は --unit)。Dify の最大チャンク長はトークン数で指定する
    SIZES = [64, 96, 128, 192, 256, 384] if args.unit == "tokens" else [128, 192, 256, 384, 512, 768]
    OVERLAPS = [0, 16, 32, 64] if args.unit == "tokens" else [0, 32, 64, 128]
    CHILD = [48, 64, 96, 128, 192] if args.unit == "tokens" else [96, 128, 192, 256, 384]
    PARENT = [0, 256, 384, 512] if args.unit == "tokens" else [0, 512, 768, 1024]     # 0=元文書を親にする

    def objective(trial):
        cfg = {"emb": args.emb, "unit": args.unit}
        cfg["strategy"] = trial.suggest_categorical("strategy", methods)
        s = cfg["strategy"]
        if s in ("general", "structure", "semantic"):
            cfg["size_tok"] = trial.suggest_categorical("size_tok", SIZES)
        if s == "general":
            cfg["overlap_tok"] = trial.suggest_categorical("overlap_tok", OVERLAPS)
        elif s == "structure":
            cfg["merge"] = trial.suggest_categorical("merge", [False, True])
        elif s == "semantic":
            cfg["sem_pct"] = trial.suggest_categorical("sem_pct", [70, 80, 90])
        elif s == "parent_child":
            cfg["child_tok"] = trial.suggest_categorical("child_tok", CHILD)
            cfg["parent_tok"] = trial.suggest_categorical("parent_tok", PARENT)
        use_rr = trial.suggest_categorical("use_rerank", [False, True])
        ctx_n = trial.suggest_int("ctx_n", 1, 8)
        cfg.update({"mode": trial.suggest_categorical("mode", ["dense", "bm25", "hybrid"]),
                    "use_rerank": use_rr, "ctx_n": ctx_n,
                    "top_k": trial.suggest_int("top_k", ctx_n, 24) if use_rr else ctx_n})
        m = eval_config(cfg, TUNE_IDX)                 # holdoutは絶対に見せない
        if mlflow:
            with mlflow.start_run(run_name=f"{args.study}-trial-{trial.number}"):
                keys = ("strategy", "unit", "size_tok", "overlap_tok", "merge", "sem_pct", "child_tok", "parent_tok",
                        "emb", "mode", "use_rerank", "top_k", "ctx_n")
                mlflow.log_params({**{k: cfg.get(k) for k in keys}, "qa": os.path.basename(args.qa), "tau": args.tau})
                mlflow.log_metrics({f"tune_{k}": v for k, v in m.items()})
        for k in ("ndcg", "mrr", "recall_chunk", "n_units", "unit_chars", "unit_tokens"):
            trial.set_user_attr(k, m[k])
        return m["recall"], m["ctx_chars"]

    study = optuna.create_study(
        study_name=args.study,
        directions=["maximize", "minimize"],           # recall↑ / 文脈コスト↓
        storage=args.storage,                          # 永続+resume(中断前提の環境)
        load_if_exists=True,
        # group=True: 条件付き探索空間(size_tok は手法によって有無が変わる等)でTPEの効きを良くする
        sampler=optuna.samplers.TPESampler(multivariate=True, group=True, seed=0))
    study.optimize(objective, n_trials=args.trials, n_jobs=1)  # 1GPU: 逐次

    # 「best」はtuneのノイズに埋もれうる → Pareto上位をholdoutで再採点して併記
    print(f"\n===== Pareto front(tune {len(TUNE_IDX)})→ holdout {len(HOLD_IDX)} 再採点 =====")
    report = []
    for t in sorted(study.best_trials, key=lambda t: -t.values[0]):
        cfg = {"emb": args.emb, "unit": args.unit, **t.params}
        cfg.setdefault("top_k", cfg["ctx_n"])          # rerank無しtrialはtop_k未記録
        h = eval_config(cfg, HOLD_IDX)
        print(f"trial#{t.number}  tune: recall={t.values[0]:.3f}/{t.values[1]:.0f}字"
              f" → holdout: recall={h['recall']:.3f} chunk={h['recall_chunk']:.3f} ndcg={h['ndcg']:.3f}"
              f"/{h['ctx_chars']:.0f}字  units={int(h['n_units'])}({h['unit_chars']:.0f}字/{h['unit_tokens']:.0f}tok)  {t.params}")
        report.append({"trial": t.number, "params": t.params, "tune": {"recall": t.values[0], "ctx_chars": t.values[1]},
                       "holdout": h})
    # 手法ごとの最良(調整用)も残す
    best_by = {}
    for t in study.trials:
        if t.state != optuna.trial.TrialState.COMPLETE:
            continue
        s = t.params["strategy"]
        if s not in best_by or t.values[0] > best_by[s]["recall"]:
            best_by[s] = {"trial": t.number, "recall": t.values[0], "ctx_chars": t.values[1], "params": t.params}
    print("\n===== 手法ごとの最良(tune) =====")
    for s, b in sorted(best_by.items(), key=lambda kv: -kv[1]["recall"]):
        print(f"{s:13s} trial#{b['trial']:3d} recall={b['recall']:.3f}/{b['ctx_chars']:.0f}字  {b['params']}")
    out = tracking.new_artifact(f"p2_pareto_{args.study}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"study": args.study, "qa": args.qa, "tau": args.tau, "unit": args.unit, "methods": methods,
                   "n_tune": len(TUNE_IDX), "n_hold": len(HOLD_IDX),
                   "baseline": {"params": base, "tune": bt, "holdout": bh},
                   "pareto": report, "best_by_method": best_by}, f, ensure_ascii=False, indent=1)
    print(f"[report] {out}")


if __name__ == "__main__":
    main()
