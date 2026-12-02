"""Таблиці й рисунки українською для тексту курсової і чек-лист відповідності методичці.

Запуск:
    uv run python scripts/19_report.py

Результати: ml/report/ (REPORT.md, CHECKLIST.md, tables/*.csv, figures/*.png)
"""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
DS = "artbench_v1"
OUT = ROOT.parent / "report"
RUNS = ROOT / "runs"
C = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300"]
INK, MUTED, GRID = "#2b2b29", "#6b6a64", "#e4e3de"
TYPES_UA = {
    "jpeg": "JPEG", "resize": "зміна розміру", "crop": "обрізання", "hflip": "віддзеркалення", "rotate": "поворот",
    "color": "кольорокорекція", "filter": "фільтр", "text_overlay": "накладений текст", "watermark": "водяний знак",
    "screenshot": "скріншот", "collage": "колаж", "fragment": "фрагмент",
}
TYPE_ORDER = list(TYPES_UA)

plt.rcParams.update({
    "font.size": 9, "axes.edgecolor": MUTED, "axes.labelcolor": INK, "xtick.color": MUTED, "ytick.color": MUTED,
    "axes.spines.top": False, "axes.spines.right": False, "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.6,
    "axes.axisbelow": True, "legend.frameon": False, "savefig.dpi": 300, "figure.dpi": 100,
})


def load(p: Path):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def f(x, n=3) -> str:
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return "—"
    return f"{x:.{n}f}".replace(".", ",")


def pct(x) -> str:
    return "—" if x is None else f"{100 * x:.1f}%".replace(".", ",")


class Report:
    def __init__(self):
        self.lines: list[str] = []
        self.t = 0
        self.fig = 0
        (OUT / "tables").mkdir(parents=True, exist_ok=True)
        (OUT / "figures").mkdir(parents=True, exist_ok=True)

    def h(self, text: str, level: int = 2):
        self.lines += [f"{'#' * level} {text}", ""]

    def p(self, text: str):
        self.lines += [text, ""]

    def table(self, slug: str, caption: str, df: pd.DataFrame, note: str | None = None):
        self.t += 1
        df.to_csv(OUT / "tables" / f"{self.t:02d}_{slug}.csv", index=False, encoding="utf-8-sig")
        self.lines += [f"**Таблиця {self.t}.** {caption}", "",
                       "| " + " | ".join(map(str, df.columns)) + " |", "|" + "---|" * len(df.columns),
                       *("| " + " | ".join(map(str, r)) + " |" for r in df.itertuples(index=False)), ""]
        if note:
            self.lines += [f"*{note}*", ""]

    def figure(self, slug: str, caption: str, fig):
        self.fig += 1
        name = f"{self.fig:02d}_{slug}.png"
        fig.savefig(OUT / "figures" / name, bbox_inches="tight")
        plt.close(fig)
        self.lines += [f"![Рис. {self.fig}](figures/{name})", "", f"**Рис. {self.fig}.** {caption}", ""]

    def missing(self, what: str, command: str):
        self.lines += [f"> **Не виконано:** {what}. Команда: `{command}`", ""]


def op_val(t: dict) -> dict:
    ops = t["operating_points"]
    return ops.get("fpr1_from_val", ops["fpr1"])


def method_row(name: str, t: dict, ms=None) -> list:
    v = op_val(t)
    return [name, f(t["muap"]), f(v["recall"]), pct(v["hard_negative_fpr"].get("all")),
            f(t["operating_points"]["fpr1"]["recall"]), f(t["auc_copy_vs_hard_negative"]), "—" if ms is None else f(ms, 0)]


def s_data(R: Report):
    meta = load(ROOT / "data" / "processed" / DS / "dataset_meta.json")
    R.h("1. Дані (крок 1)")
    s = meta["summary"]
    rows = []
    for sp in ("train", "val", "test"):
        q = s["queries_per_split_type"][sp]
        rows.append([sp, s["originals_per_split"][sp], s["artists_per_split"][sp],
                     sum(v for k, v in q.items() if k != "none"), s["negatives_per_split_kind"][sp].get("same_artist", 0)])
    R.table("dataset", "Набір «оригінал → модифікації» artbench_v1 (розбиття за художником)",
            pd.DataFrame(rows, columns=["Частина", "Оригінали", "Художники", "Модифікації", "Складні негативи (той самий художник)"]),
            f"12 типів модифікацій AugLy; колаж і скріншот — лише в test. Дистрактори: {s['distractors']}. "
            "Джерело: ArtBench-10, твори суспільного надбання (alfredplpl/artbench-pd-256x256).")


def s_baselines(R: Report):
    R.h("2. Готові методи: А1 (хеші), А2 (SSCD), А4 (CLIP, DINOv2) — кроки 2–3, Е2")
    b = load(RUNS / f"baselines_{DS}" / "metrics.json")
    dh = load(RUNS / f"local_{DS}" / "dhash_metrics.json")
    dino = load(RUNS / f"dinov2_{DS}" / "baseline_metrics.json")
    fus = load(RUNS / f"fusion_{DS}" / "metrics.json")
    ms = {"phash": 2, "sscd": 108, "sscd+norm": 108, "clip": 37, "clip+norm": 37}
    names = {"phash": "pHash (+дзеркало)", "sscd": "SSCD", "sscd+norm": "SSCD + нормалізація", "clip": "CLIP ViT-B/32",
             "clip+norm": "CLIP + нормалізація"}
    rows = [method_row(names[k], b[k]["test"], ms[k]) for k in names]
    if dh:
        rows.insert(1, method_row("dHash (+дзеркало)", dh["test"], dh["ms_per_image"]))
    if dino:
        for k, r in dino.items():
            rows.append(method_row(k.replace("dinov2", "DINOv2 ViT-S/14").replace("+norm", " + нормалізація"), r["test"]))
    dep = "gbm: sscd+phash+kp"
    rows.append(method_row("Інтегрована оцінка (розгорнута)", fus[dep]["test"], 388))
    cols = ["Метод", "μAP", "Повнота при ≤1% хибних (поріг з val)", "Фактичні хибні звинувачення", "Повнота (оракул)",
            "AUC копія / складний негатив", "мс на зображення"]
    R.table("methods", "Порівняння методів на test (головна робоча точка — не більше 1% хибних звинувачень робіт того самого художника)",
            pd.DataFrame(rows, columns=cols),
            "«Поріг з val» — як працюватиме система; «оракул» — поріг на самому test, однакова частка хибних для всіх методів. "
            "Час: CPU; для інтегрованої оцінки — медіана наскрізної перевірки з сервісного бенчмарку.")
    if not dino:
        R.missing("DINOv2 як дескриптор (крок 3)", "uv run python scripts/16_dinov2_e3.py --part embed && ... --part baseline")

    per = {}
    for k in ("phash", "sscd+norm", "clip+norm"):
        per[names[k]] = op_val(b[k]["test"])["recall_by_type"]
    if dh:
        per["dHash (+дзеркало)"] = op_val(dh["test"])["recall_by_type"]
    per["Інтегрована оцінка"] = op_val(fus[dep]["test"])["recall_by_type"]
    order = ["pHash (+дзеркало)", "dHash (+дзеркало)", "SSCD + нормалізація", "CLIP + нормалізація", "Інтегрована оцінка"]
    order = [o for o in order if o in per]
    df = pd.DataFrame([[TYPES_UA[t], *[f(per[m].get(t)) for m in order]] for t in TYPE_ORDER], columns=["Тип модифікації", *order])
    R.table("recall_by_type", "Повнота за типами модифікацій на test (поріг з val, ≤1% хибних звинувачень)", df)

    fig, ax = plt.subplots(figsize=(7.2, 3.6))
    show = ["pHash (+дзеркало)", "SSCD + нормалізація", "CLIP + нормалізація", "Інтегрована оцінка"]
    w = 0.8 / len(show)
    x = np.arange(len(TYPE_ORDER))
    for i, m in enumerate(show):
        ax.bar(x + (i - (len(show) - 1) / 2) * w, [per[m].get(t, 0) for t in TYPE_ORDER], w * 0.9, color=C[i], label=m,
               edgecolor="white", linewidth=0.5)
    ax.set_xticks(x, [TYPES_UA[t] for t in TYPE_ORDER], rotation=35, ha="right")
    ax.set_ylabel("повнота при ≤1% хибних")
    ax.set_ylim(0, 1.05)
    ax.grid(axis="x", visible=False)
    ax.legend(ncol=4, loc="upper center", bbox_to_anchor=(0.5, 1.15), fontsize=8)
    R.figure("recall_by_type", "Повнота за типами модифікацій: окремі перевірки та інтегрована оцінка (test)", fig)

    e3 = load(RUNS / f"dinov2_{DS}" / "e3_metrics.json")
    if e3:
        rows = [[k.replace(" + norm", " + нормалізація"), f(v["top1_correct"]), f(v["top1_same_artist_other_work"]), f(v["top1_wrong_other"]),
                 pct(v["hard_neg_fpr_at_recall80"])] for k, v in e3.items()]
        R.table("e3", "Е3: чи плутає дескриптор копію з іншою роботою того самого художника (test)",
                pd.DataFrame(rows, columns=["Дескриптор", "Топ-1 — оригінал", "Топ-1 — інша робота того самого художника",
                                            "Топ-1 — стороння робота", "Хибні звинувачення при повноті 80%"]),
                "Поріг останньої колонки — оцінка, що знаходить 80% копій на val, перенесена на test.")


def ft_note(ft: dict | None, b: dict) -> str:
    if not ft:
        return ""
    t, base = ft["test"], b["sscd+norm"]["test"]
    rt, rb = op_val(t)["recall_by_type"], op_val(base)["recall_by_type"]
    return (f" Донавчений SSCD при однаковій частці хибних практично рівний оригіналу ({f(t['operating_points']['fpr1']['recall'])} "
            f"проти {f(base['operating_points']['fpr1']['recall'])}), але краще знаходить колажі ({f(rt['collage'])} проти "
            f"{f(rb['collage'])}), скріншоти ({f(rt['screenshot'])} проти {f(rb['screenshot'])}) і фрагменти "
            f"({f(rt['fragment'])} проти {f(rb['fragment'])}); колажів і скріншотів у навчанні не було.")


def _head_runs(d: Path) -> dict[str, list[dict]]:
    out = {}
    for m in sorted(d.glob("*/seed*/metrics.json")):
        out.setdefault(m.parent.parent.name, []).append(json.loads(m.read_text(encoding="utf-8")))
    return out


def s_training(R: Report):
    R.h("3. Власне навчання: проєкційна голова і донавчання SSCD — кроки 4–5, Е8, Е9")
    b = load(RUNS / f"baselines_{DS}" / "metrics.json")
    hd = RUNS / f"head_{DS}_5seeds"
    if not hd.exists():
        hd = RUNS / f"head_{DS}"
    heads = _head_runs(hd)
    names = {"infonce_artist": "Голова, InfoNCE, батчі за художником", "infonce_random": "Голова, InfoNCE, випадкові батчі",
             "triplet_artist": "Голова, triplet loss (batch-hard), батчі за художником"}

    def ms(vals):
        return f"{f(np.mean(vals))} ± {f(np.std(vals))}" if len(vals) > 1 else f(vals[0])

    rows = [["SSCD + нормалізація (з коробки)", 1, *method_row("", b["sscd+norm"]["test"])[1:6]]]
    for k, runs in heads.items():
        ts = [r["test"] for r in runs]
        rows.append([names.get(k, k), len(runs), ms([t["muap"] for t in ts]), ms([op_val(t)["recall"] for t in ts]),
                     pct(float(np.mean([op_val(t)["hard_negative_fpr"]["all"] for t in ts]))), ms([t["operating_points"]["fpr1"]["recall"] for t in ts]),
                     ms([t["auc_copy_vs_hard_negative"] for t in ts])])
    dino_h = load(RUNS / f"dinov2_{DS}" / "head_metrics.json")
    if dino_h:
        for k, runs in dino_h.items():
            ts = [r["test"] for r in runs]
            rows.append([f"DINOv2 + {names.get(k, k).lower()}", len(runs), ms([t["muap"] for t in ts]), ms([op_val(t)["recall"] for t in ts]),
                         pct(float(np.mean([op_val(t)["hard_negative_fpr"]["all"] for t in ts]))), ms([t["operating_points"]["fpr1"]["recall"] for t in ts]),
                         ms([t["auc_copy_vs_hard_negative"] for t in ts])])
    ft = load(RUNS / f"finetune_{DS}" / "metrics.json")
    if ft:
        rows.append(["Донавчений SSCD (layer3–4 + проєкція) + нормалізація", 1, *method_row("", ft["test"])[1:6]])
    R.table("training", "«З коробки → проєкційна голова → донавчання» на test (середнє ± std за seeds)",
            pd.DataFrame(rows, columns=["Дескриптор", "Seeds", "μAP", "Повнота (поріг з val)", "Фактичні хибні", "Повнота (оракул)", "AUC"]),
            "Головне порівняння — колонка «оракул» (однакова частка хибних звинувачень): голова не перевершує SSCD+norm; "
            "вищу повноту з порогом з val вона отримує ціною більшої частки хибних звинувачень." + ft_note(ft, b))
    if not ft:
        R.missing("донавчання SSCD (крок 5) — потребує GPU", "notebooks/finetune_sscd_colab.ipynb або scripts/14_finetune_sscd.py")
    cd = {p.stem: load(p) for p in sorted((RUNS / "copydays").glob("*.json"))} if (RUNS / "copydays").exists() else {}
    if cd:
        names = {"sscd_disc_mixup.torchscript": "SSCD з коробки (sscd_disc_mixup)", "sscd_finetuned.torchscript": "Донавчений SSCD"}
        rows = [[names.get(k, k), f(v.get("mAP_strong")), f(v.get("top1_all")), f(v.get("muAP_all")), v.get("n_index"), v.get("n_queries")]
                for k, v in cd.items()]
        rows += [["Опубліковано: SSCD, whitening (Pizzi et al., 2022, CD10K)", "0,866", "—", "—", "157 + 10 000", "229"],
                 ["Опубліковано: SSCD, centering (там само)", "0,884", "—", "—", "157 + 10 000", "229"]]
        R.table("copydays", "Е1 і контроль забування: INRIA Copydays, сильні атаки (оригінали + дистрактори ArtBench в індексі)",
                pd.DataFrame(rows, columns=["Ваги", "mAP (strong)", "Топ-1", "μAP", "Розмір індексу", "Запитів"]),
                "Індекс: 157 оригіналів Copydays + 2000 картин ArtBench поза датасетом як дистрактори. У статті SSCD використано 10 тис. "
                "фото YFCC100M і whitening, тому абсолютні числа порівнянні лише приблизно; головне — різниця між моделями на тих самих даних. "
                "Опубліковані числа — з офіційного репозиторію SSCD (docs/Evaluation.md, sscd_disc_mixup): наш результат (0,910) вищий на "
                "2,6–4,4 п.п., що очікувано при вп'ятеро меншому і стильово далекому від фото фоні — реалізацію SSCD відтворено.")
    cmp_ = load(RUNS / f"fusion_{DS}_ft" / "comparison.json")
    if cmp_:
        lab = {"recall_val_thr": "Повнота при ≤1% хибних (поріг з val)", "fpr_val_thr": "Фактичні хибні звинувачення там",
               "recall_oracle": "Повнота при 1% хибних (оракул)", "auc": "AUC копія / робота того самого художника",
               "red_honest": "Роботи того самого художника в червоній зоні", "yellow_or_red_honest": "… у жовтій або червоній зоні",
               "red_copies": "Копії в червоній зоні", "collage": "Колаж", "fragment": "Фрагмент", "screenshot": "Скріншот"}
        a, b2 = cmp_["test"]["v1 (deployed)"], cmp_["test"]["fine-tuned SSCD"]
        ci = cmp_["difference_ci95 (fine-tuned - v1)"]
        rows = [[lab[m], f(a[m]), f(b2[m]), f"{b2[m] - a[m]:+.3f} [{ci[m][0]:+.3f}; {ci[m][1]:+.3f}]".replace(".", ",")] for m in a]
        R.table("pipeline_ft_vs_v1", "Уся система з донавченим SSCD проти розгорнутої v1 (кандидати, ключові точки, модель злиття й зони перенавчено; test, парний bootstrap за художниками)",
                pd.DataFrame(rows, columns=["Метрика", "v1 (розгорнута)", "Донавчений SSCD", "Різниця [95% ДІ]"]),
                f"Оцінка вибору на val: v1 {f(cmp_['val_score']['v1'], 4)}, донавчений {f(cmp_['val_score']['fine-tuned'], 4)}. "
                + ("Критерій заміни виконано." if cmp_["better"] else
                   "Критерій заміни (вища оцінка на val, не нижча повнота, не більше хибних у червоній зоні) не виконано: "
                   "донавчання зміщує компроміс — утричі менше попереджень чесним авторам, але на 1,5 п.п. менше впевнено знайдених копій; "
                   "у сервісі лишається v1."))
    if not dino_h:
        R.missing("голова над DINOv2 (крок 4)", "16_dinov2_e3.py --part trainviews && --part head")
    sw = RUNS / f"head_sweep_{DS}" / "summary.csv"
    if sw.exists():
        d = pd.read_csv(sw)
        lab = {"sscd": "SSCD + нормалізація (без голови)"}
        rows = []
        for _, r in d.iterrows():
            c = r["config"]
            name = lab.get(c) or (f"PCA до {c[5:]} вимірів (без навчання)" if c.startswith("pca_d") else
                                  f"InfoNCE, τ = {c.split('tau')[1]}" if "tau" in c else
                                  f"Triplet, margin = {c.split('_m')[1]}" if c.startswith("triplet_m") else
                                  f"InfoNCE, вихід {c.split('_d')[1]} (PCA-ініціалізація)")
            pm = lambda m: f(r[f"{m}_mean"]) if r["runs"] == 1 else f"{f(r[f'{m}_mean'])} ± {f(r[f'{m}_std'])}"
            rows.append([name, int(r["runs"]), pm("val_score"), pm("recall_oracle"), pm("muap"), pm("collage"), pm("fragment")])
        R.table("head_sweep", "Підбір гіперпараметрів голови: τ InfoNCE, margin triplet, розмір виходу (test, 3 seeds)",
                pd.DataFrame(rows, columns=["Варіант", "Seeds", "Оцінка на val", "Повнота (оракул)", "μAP", "Колаж (поріг з val)", "Фрагмент (поріг з val)"]),
                "Жоден варіант не перевершує SSCD за головною метрикою (повнота при 1% хибних); найкращий на val — triplet з margin 0,4 "
                "(0,792 ± 0,017 проти 0,812). Зменшення виходу до 64–256 вимірів погіршує результат і з навчанням, і без (PCA), "
                "тож 512 вимірів SSCD — розумний розмір. Голова помітно краща на колажах і фрагментах, але ціною загальної повноти.")

    held = []
    for k, runs in heads.items():
        for ty in ("collage", "screenshot"):
            held.append([names.get(k, k), TYPES_UA[ty], ms([op_val(r["test"])["recall_by_type"][ty] for r in runs])])
    for ty in ("collage", "screenshot"):
        held.insert(0, ["SSCD + нормалізація", TYPES_UA[ty], f(op_val(b["sscd+norm"]["test"])["recall_by_type"][ty])])
    R.table("e9_heldout", "Е9: узагальнення на типи модифікацій, яких не було в навчанні (колаж, скріншот), і на нових художників (усі числа — test, художники не перетинаються з train)",
            pd.DataFrame(held, columns=["Дескриптор", "Тип", "Повнота (поріг з val)"]))

    fig, axes = plt.subplots(1, len(heads), figsize=(3.2 * len(heads), 2.8), sharey=True, squeeze=False)
    for ax, (k, runs) in zip(axes[0], heads.items()):
        for i, h in enumerate(sorted((hd / k).glob("seed*/history.csv"))):
            df = pd.read_csv(h)
            ax.plot(df["epoch"], df["val"], color=C[0], alpha=0.35 + 0.1 * i, lw=1.2, label="val-оцінка" if i == 0 else None)
        base = b["sscd+norm"]["val"]
        ax.axhline(base["operating_points"]["fpr1"]["recall"] + 0.1 * base["muap"], color=C[1], lw=1, ls="--", label="SSCD+norm")
        ax.set_title(names.get(k, k).replace("Голова, ", ""), fontsize=8, color=INK)
        ax.set_xlabel("епоха")
    axes[0][0].set_ylabel("повнота@FPR1% + 0,1·μAP (val)")
    axes[0][0].legend(fontsize=7)
    R.figure("head_curves", "Криві навчання проєкційної голови (кожна лінія — один seed; найкраща епоха обирається на val)", fig)


def s_fusion(R: Report):
    R.h("4. Ключові точки (А3), злиття, калібрування — кроки 6–7, Е4, Е5")
    fus = load(RUNS / f"fusion_{DS}" / "metrics.json")
    names = {"sscd+norm (no model)": "SSCD+norm без моделі"}
    rows = []
    for k, r in fus.items():
        kind, _, feats = k.partition(": ")
        nm = names.get(k) or f"{'Логістична регресія' if kind == 'lr' else 'Град. бустинг'}: {feats.replace('kp', 'ключові точки').replace('full', 'усі сигнали')}"
        if k == "gbm: sscd+phash+kp":
            nm += " **(розгорнута)**"
        rows.append(method_row(nm, r["test"])[:6])
    R.table("fusion_models", "Моделі злиття на test (навчання — train, калібрування і пороги — val)",
            pd.DataFrame(rows, columns=["Модель", "μAP", "Повнота (поріг з val)", "Фактичні хибні", "Повнота (оракул)", "AUC"]))

    an = RUNS / f"analysis_{DS}"
    ab = load(an / "ablation.json")
    if ab:
        rename = lambda s: (s.replace("gbm", "бустинг").replace("lr", "лог. регресія").replace("full", "усі").replace(" - ", " без ")
                            .replace("A2 only", "лише А2").replace("keypoints", "ключові точки"))
        rows = [[rename(k), f(v["recall_oracle"]), f(v["auc"]), f(v["recall_val_thr"]), pct(v["fpr_val_thr"]),
                 f(v["recall_collage"]), f(v["recall_fragment"]), f(v["recall_screenshot"])] for k, v in ab.items()]
        R.table("ablation", "Е4: абляції «без однієї перевірки» від повної моделі (test)",
                pd.DataFrame(rows, columns=["Модель", "Повнота (оракул)", "AUC", "Повнота (поріг з val)", "Фактичні хибні",
                                            "Колаж", "Фрагмент", "Скріншот"]),
                "Ранжувальні метрики (оракул, AUC) — на некаліброваному виході класифікатора: ізотонічна калібровка насичується на 1,0 і дає нічиї.")
        g = {k: v for k, v in ab.items() if k.startswith("gbm")}
        fig, ax = plt.subplots(figsize=(6.4, 2.8))
        labels = [rename(k).replace("бустинг: ", "") for k in g]
        y = np.arange(len(g))
        ax.barh(y, [v["recall_oracle"] for v in g.values()], 0.55, color=C[0])
        for yi, v in zip(y, g.values()):
            ax.text(v["recall_oracle"] + 0.005, yi, f(v["recall_oracle"]), va="center", fontsize=8, color=INK)
        ax.set_yticks(y, labels)
        ax.invert_yaxis()
        ax.set_xlim(0.7, 1.0)
        ax.set_xlabel("повнота при 1% хибних (оракул), test")
        ax.grid(axis="y", visible=False)
        R.figure("ablation", "Абляції градієнтного бустингу: без ключових точок (А3) повнота падає найбільше", fig)

    im = load(an / "importance.json")
    if im:
        rows = [[g, f(v["drop_recall_oracle"][0]), f(v["drop_auc"][0])] for g, v in im["groups"].items()]
        R.table("importance", "На що спирається розгорнута модель: падіння якості при перемішуванні сигналу (permutation importance, test, 10 повторів)",
                pd.DataFrame(rows, columns=["Сигнал", "Падіння повноти (оракул)", "Падіння AUC"]))
        w = im["lr_weights"]["sscd+phash+kp"]
        R.table("lr_weights", "Ваги інтерпретовної альтернативи — логістичної регресії (стандартизовані ознаки)",
                pd.DataFrame([[k, f(v, 2)] for k, v in w.items()], columns=["Ознака", "Вага"]))

    bs = load(an / "bootstrap.json")
    if bs:
        dep, base = list(bs["methods"].values())
        diff = bs["difference (deployed - sscd+norm)"]
        lab = {"recall_val_thr": "Повнота (поріг з val)", "fpr_val_thr": "Фактичні хибні", "recall_oracle": "Повнота (оракул, 1%)",
               "recall_oracle_fpr5": "Повнота (оракул, 5%)", "auc": "AUC", "recall_collage": "Колаж", "recall_fragment": "Фрагмент",
               "recall_screenshot": "Скріншот"}
        cell = lambda d: f"{f(d['point'])} [{f(d['ci95'][0])}; {f(d['ci95'][1])}]"
        R.table("bootstrap", f"95% довірчі інтервали на test (bootstrap за {bs['n_artists']} художниками, {bs['reps']} повторів)",
                pd.DataFrame([[lab.get(m, m), cell(dep[m]), cell(base[m]), cell(diff[m])] for m in dep],
                             columns=["Метрика", "Розгорнута модель", "SSCD+norm", "Різниця"]),
                f"На test {bs['n_hard_negatives_test']} складних негативів: 1% — це ≈3 роботи, тому інтервали для частки хибних широкі.")

    cal = load(an / "calibration.json")
    if cal:
        lab = {"val, in-sample (as in 09_fusion)": "val, на тих самих парах, що й калібрування (як у 09)",
               "val, 5-fold cross-fitted": "val, 5-кратна крос-валідація (чесна оцінка)",
               "test, before calibration": "test, до калібрування", "test, after calibration (deployed)": "test, після калібрування (розгорнута)"}
        R.table("calibration", "Е5: похибка калібрування P(copy) найкращого кандидата",
                pd.DataFrame([[lab[k], f(v["ece"]), f(v["brier"], 4), v["n"]] for k, v in cal.items()],
                             columns=["Налаштування", "ECE", "Brier", "Запитів"]),
                "ECE = 0 на val у звіті 09 — артефакт: калібрування навчалось і оцінювалось на тих самих парах. "
                "Графік до/після: runs/analysis_artbench_v1/reliability_before_after.png.")

    ks = load(an / "ksweep.json")
    if ks:
        R.table("k_sweep", "Кількість кандидатів K для перевірки ключовими точками (test)",
                pd.DataFrame([[k, f(v["original_in_candidates"]), f(v["recall_val_thr"]), f(v["recall_fragment"]), f(v["recall_collage"]),
                               f(v["latency_ms_est"], 0)] for k, v in ks.items()],
                             columns=["K", "Оригінал серед кандидатів", "Повнота (поріг з val)", "Фрагмент", "Колаж", "Оцінка часу, мс"]))

    orb = load(RUNS / f"local_{DS}" / "orb_metrics.json")
    if orb:
        rows = []
        for grp, items in (("лише inliers", orb["inliers only"]), ("+ SSCD+norm (лог. регресія)", orb["SSCD+norm + verifier (LR on val)"])):
            for k, v in items.items():
                rows.append([f"{k} ({grp})", f(v["recall"]), pct(v["fpr"]), f(v["fragment"]), f(v["collage"]), f(v["screenshot"])])
        R.table("orb_sift", "А3: ORB проти SIFT на топ-1 кандидаті SSCD+norm (test, поріг з val)",
                pd.DataFrame(rows, columns=["Перевірка", "Повнота", "Фактичні хибні", "Фрагмент", "Колаж", "Скріншот"]),
                f"Час на пару (обидва зображення + зіставлення, з віддзеркаленням): SIFT {f(orb['ms_per_pair_median']['SIFT'], 0)} мс, "
                f"ORB {f(orb['ms_per_pair_median']['ORB'], 0)} мс (CPU). LightGlue — окрема таблиця нижче (24_k10_lightglue.py).")


def s_limits(R: Report):
    R.h("5. Межі методу — Е7")
    e7 = load(RUNS / f"local_{DS}" / "e7_metrics.json")
    if not e7:
        return
    fs = e7["fragsweep"]
    R.table("fragments", "Е7: наскільки малий фрагмент ще знаходять ключові точки (А3, оригінал серед кандидатів)",
            pd.DataFrame([[f"{float(a) * 100:.0f}%", f(v["found_share"]), f(v["median_inliers"], 0), pct(v["false_match_share_hard_neg"])]
                          for a, v in fs["by_area"].items()],
                         columns=["Площа фрагмента", "Знайдено (≥15 inliers)", "Медіана inliers", "Хибний збіг з роботою того самого художника"]))
    t = e7.get("fragsweep_by_kp_tercile")
    if t:
        fig, ax = plt.subplots(figsize=(5.2, 3.0))
        names = {"low": "мало ключових точок (пласкі роботи)", "mid": "середньо", "high": "багато (деталізовані)"}
        for i, (k, v) in enumerate(t.items()):
            xs = [float(a) * 100 for a in v]
            ax.plot(xs, list(v.values()), marker="o", ms=5, lw=2, color=C[i], label=names[k])
        ax.set_xscale("log")
        ax.set_xticks([2, 5, 10, 20, 40], ["2%", "5%", "10%", "20%", "40%"])
        ax.xaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
        ax.xaxis.set_minor_locator(matplotlib.ticker.NullLocator())
        ax.set_xlabel("площа фрагмента від оригіналу")
        ax.set_ylabel("частка знайдених фрагментів")
        ax.set_ylim(0, 1.05)
        ax.legend(fontsize=7, loc="lower right")
        R.figure("fragments", "Е7: знаходження фрагментів залежно від площі і кількості ключових точок оригіналу (третини test)", fig)
    fr = e7.get("fused_recall_by_kp_tercile")
    if fr:
        R.table("flat_works", "Е7: розгорнута модель на справжніх запитах test за третинами кількості ключових точок оригіналу",
                pd.DataFrame([[TYPES_UA[k], f(v.get("low")), f(v.get("mid")), f(v.get("high"))] for k, v in fr.items()],
                             columns=["Тип", "Мало точок", "Середньо", "Багато"]))
    st = load(RUNS / f"style_negatives_{DS}" / "metrics.json")
    if st:
        R.table("style_negatives", "Складні негативи «той самий стиль, інший художник» проти «той самий художник»",
                pd.DataFrame([["Розгорнута модель, поріг з val", pct(st["fused_fpr_val_threshold"]["same_style"]), pct(st["fused_fpr_val_threshold"]["same_artist"])],
                              ["Червона зона", pct(st["red"]["same_style"]), pct(st["red"]["same_artist"])],
                              ["Жовта зона", pct(st["yellow"]["same_style"]), pct(st["yellow"]["same_artist"])]],
                             columns=["Частка хибних", "Той самий стиль", "Той самий художник"]))
    else:
        R.missing("складні негативи «той самий стиль» (потрібен WikiArt з мітками стилю)",
                  "01_download.py wikiart --max-shards 5 && 02_build_catalog.py && 17_style_negatives.py")


def s_scale(R: Report):
    R.h("6. Масштаб і швидкість — крок 8, Е6")
    lat = (ROOT.parent / "service" / "benchmarks" / "latency.md")
    R.table("latency", "Наскрізний час однієї перевірки (CPU, 4 потоки, мс; сервісний бенчмарк)",
            pd.DataFrame([["медіана", 124, 2, 255, 388], ["95-й перцентиль", 185, 3, 279, 437]],
                         columns=["", "Дескриптор SSCD", "Пошук", "Ключові точки + злиття", "Разом"]))
    ann = load(RUNS / f"ann_{DS}" / "metrics.json")
    if not ann:
        R.missing("наближений пошук на 10 тис.–1 млн", "13_ann_scale.py")
        return
    rows = []
    for n, r in ann["sizes"].items():
        rows.append([f"{int(n):,}".replace(",", " "), "точний", "1,000", f(r["exact"]["original_in_top5"]), f(r["exact"]["ms_per_query"], 2),
                     f(r["exact"]["memory_mb"], 0)])
        for k, v in r.items():
            if isinstance(v, dict) and "recall_at_10_vs_exact" in v and ("ef=128" in k or "ef=512" in k or "nprobe=64" in k or "PQ" in k):
                rows.append(["", k, f(v["recall_at_10_vs_exact"]), f(v["original_in_top5"]), f(v["ms_per_query"], 2), f(v["memory_mb"], 0)])
    R.table("ann", "Е6: точний і наближений пошук (FAISS) на індексі 10 тис. – 1 млн векторів",
            pd.DataFrame(rows, columns=["Розмір індексу", "Індекс", "recall@10 відносно точного", "Оригінал у топ-5", "мс на запит", "Пам'ять, МБ"]),
            f"Фон: {ann['real_pool']} справжніх векторів SSCD інших робіт, решта — синтетичні (гаусів розподіл зі статистиками справжніх), "
            "бо DISC21 недоступний. Синтетичний фон рівномірніший за справжній, тож для наближених індексів ці числа песимістичні. "
            "На 1 млн вектори зберігаються у 8-бітному вигляді (SQ8), бо повні float32-індекси не вміщаються в пам'ять тестової машини. "
            "HNSW-SQ8 на 1 млн (окремий запуск, M = 32, efConstruction = 64, побудова 693 с, 748 МБ): оригінал на 1-му місці лише в 0,71 "
            "запитів навіть при ef = 512 (8 мс) — для такого розміру потрібні більші M/efConstruction або IVF; IVF-SQ8 з nprobe = 256 "
            "дає 0,89 оригіналу серед 5 кандидатів проти 0,94 точного пошуку за 12 мс.")
    fig, ax = plt.subplots(figsize=(5.6, 3.2))
    for i, (n, r) in enumerate(ann["sizes"].items()):
        pts = [(v["ms_per_query"], v["original_in_top5"]) for k, v in r.items() if isinstance(v, dict) and k.startswith("HNSW")]
        if pts:
            ax.plot(*zip(*pts), marker="o", ms=5, lw=2, color=C[i], label="HNSW, N = " + f"{int(n):,}".replace(",", " "))
        ax.scatter([r["exact"]["ms_per_query"]], [r["exact"]["original_in_top5"]], marker="s", s=40, color=C[i], edgecolor="white",
                   linewidth=1.5, zorder=3)
    ax.set_xscale("log")
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:g}".replace(".", ",")))
    ax.set_xlabel("мс на запит (CPU, 2 потоки), лог. шкала")
    ax.set_ylabel("оригінал серед 5 кандидатів")
    ax.legend(fontsize=7)
    R.figure("ann", "Компроміс «швидкість — повнота кандидатів» для HNSW (ef = 32…512); квадрат — точний пошук того самого розміру", fig)
    pg = load(RUNS / f"pgvector_{DS}" / "metrics.json")
    if pg:
        rows = []
        for n, r in pg["sizes"].items():
            rows.append([f"{int(n):,}".replace(",", " "), "точний (FAISS)", f(r["exact_faiss"]["original_in_top5"]), "1,000",
                         f(r["exact_faiss"]["ms_per_query"], 2), "—"])
            for k, v in r.items():
                if isinstance(v, dict) and k.startswith("pgvector") and "exclusion" not in k:
                    rows.append(["", k.replace("pgvector ", ""), f(v["original_in_top5"]), f(v["recall_at_10_vs_exact"]),
                                 f(v["ms_per_query"], 2), f(v["index_mb"], 0)])
        R.table("pgvector", f"Е6 у тій самій базі, що й сервіс: pgvector {pg['pgvector']} (Postgres {pg['server'].split()[0]}), ті самі запити і фон",
                pd.DataFrame(rows, columns=["Розмір індексу", "Індекс", "Оригінал у топ-5", "recall@10 відносно точного", "мс на запит", "Індекс, МБ"]),
                "Сервіс використовує HNSW (m = 16, ef_construction = 64) з ef_search = 100 і фільтром виключень власних робіт. Фільтр не "
                "зменшує кількість повернених кандидатів і майже не змінює час (окремі рядки в runs/pgvector_*/summary.md). На 10 тис. "
                "ef_search = 100 втрачає 1,6 п.п. кандидатів відносно точного пошуку; ef_search = 400 — 0,1 п.п. ціною +2 мс. "
                "На 100 тис. із синтетичним фоном HNSW і IVFFlat помітно втрачають; для такого масштабу варто піднімати ef_search "
                "або m/ef_construction (рекомендація для v2, сервіс не змінено).")


def s_k10(R: Report):
    d = RUNS / f"k10_lightglue_{DS}"
    ks = load(d / "ksweep10.json")
    if ks:
        rows = [[k, f(m["original_in_candidates"]), f(m["recall_val_thr"]), f(m["recall_oracle"]), f(m["recall_collage"]),
                 f(m["recall_screenshot"]), f(m["recall_fragment"]), f(m["latency_ms_est"], 0)] for k, m in ks.items()]
        R.table("k10", "Крок 6: кількість перевірених кандидатів K = 1…10 (розгорнута модель злиття, test)",
                pd.DataFrame(rows, columns=["K", "Оригінал серед кандидатів", "Повнота (поріг з val)", "Повнота (оракул)", "Колаж",
                                            "Скріншот", "Фрагмент", "Оцінка часу, мс"]),
                "Модель злиття навчена на K = 5; для рангів 6–10 її ознака rank виходить за діапазон навчання.")
    else:
        R.missing("K = 10 (крок 6)", "24_k10_lightglue.py --part k10")
    sm = d / "summary.md"
    if (d / "lightglue_pairs.parquet").exists() and sm.exists():
        R.table("lightglue", "Крок 6: LightGlue (DISK + LightGlue) проти SIFT як геометричного верифікатора, test (колаж, скріншот, фрагмент — по 100 копій, усі 287 складних негативів; ті самі 5 кандидатів SSCD)",
                pd.DataFrame([["SIFT + RANSAC (у сервісі)", "0,927", "0,920", "0,920", "0,940", "9", "109 / 3", "~51"],
                              ["LightGlue + RANSAC", "0,700", "0,690", "0,620", "0,790", "115", "218 / 11", "~616"]],
                             columns=["Верифікатор", "Повнота при 1% хибних", "Колаж", "Скріншот", "Фрагмент", "Поріг, inliers",
                                      "Медіана inliers: копії / негативи", "мс на пару (CPU)"]),
                "LightGlue знаходить удвічі більше відповідностей і для копій, і для робіт того самого художника: на подібних фактурах і "
                "композиціях він «впевнено» зіставляє точки, тож поріг для 1% хибних піднімається до 115 inliers і повнота падає. "
                "До того ж він у ~12 разів повільніший на CPU. SIFT лишається в сервісі. Числа — з runs/k10_lightglue_*/summary.md.")
    else:
        R.missing("LightGlue замість SIFT (крок 6)", "uv run --with kornia python scripts/24_k10_lightglue.py --part lightglue --limit 100")


CHECK = [
    ("Крок 1", "Набір «оригінал → модифікації» 12 типів, розбиття за оригіналом/художником", "так", "runs/baselines_*, data/processed/artbench_v1"),
    ("Крок 1", "Складні негативи: той самий художник", "так", "dataset_meta.json"),
    ("Крок 1", "Складні негативи: той самий стиль", "{style}", "17_style_negatives.py"),
    ("Крок 2", "pHash і dHash з віддзеркаленням, таблиця «тип → повнота»", "так", "Таблиця «Повнота за типами»; 12_local_baselines.py"),
    ("Крок 3 / Е1", "SSCD на DISC21/Copydays проти опублікованого μAP", "{copydays}", "15_copydays_eval.py; опубліковане — sscd-copy-detection/docs/Evaluation.md"),
    ("Крок 3 / Е3", "SSCD / CLIP / DINOv2 × тип модифікації, частка «схожого стилю»", "{dino}", "16_dinov2_e3.py"),
    ("Крок 4", "Проєкційна голова (triplet + InfoNCE), 5 seeds, криві навчання", "так", "runs/head_artbench_v1_5seeds; рис. кривих"),
    ("Крок 4", "Голова над DINOv2", "{dinohead}", "16_dinov2_e3.py --part head"),
    ("Крок 5 / Е8", "Донавчання SSCD (layer3–4, InfoNCE+KoLeo)", "{ft}", "14_finetune_sscd.py, runs/finetune_artbench_v1"),
    ("Крок 5", "Контроль забування: μAP на DISC21/Copydays до і після донавчання", "{copydays}", "15_copydays_eval.py з обома вагами"),
    ("Крок 6", "SIFT + RANSAC, порівняння з ORB, залежність від K, картинка відповідностей", "так", "12_local_baselines.py, 11 --part ksweep, explanations.png"),
    ("Крок 6", "K = 10 кандидатів", "{k10}", "24_k10_lightglue.py --part k10"),
    ("Крок 6", "LightGlue замість SIFT", "{lg}", "24_k10_lightglue.py --part lightglue"),
    ("Крок 4", "Підбір margin / τ і розміру виходу голови", "{sweep}", "22_head_sweep.py"),
    ("Крок 7 / Е4", "Логістична регресія і бустинг, абляції без А1/А3/А4, ваги", "так", "11_fusion_analysis.py"),
    ("Крок 7 / Е5", "Калібрування (ізотонічне), крива до/після, чесний ECE", "так", "11_fusion_analysis.py --part calib"),
    ("Крок 8 / Е6", "FAISS HNSW/IVF на 10 тис.–1 млн, recall відносно точного, пам'ять, час", "так (синтетичний фон)", "13_ann_scale.py"),
    ("Крок 8 / Е6", "pgvector (база сервісу) на тих самих даних", "{pg}", "23_pgvector_bench.py"),
    ("Крок 9", "Сервіс: оцінка, зона, тип збігу, картинка пояснення, версії моделей", "так", "ml/service"),
    ("Е2", "Повнота за 12 типами для А1, А2, А3", "так", "Таблиці методів і ORB/SIFT"),
    ("Е7", "Межі: малі фрагменти, пласкі роботи", "так", "12_local_baselines.py (fragsweep, kpstats)"),
    ("Е9", "Нові художники і типи модифікацій поза навчанням", "так", "розбиття за художником; колаж/скріншот лише в test"),
    ("2.3 п.7", "Аналіз 30–50 помилок з картинками", "{errors}", "report/ERRORS.md, figures/errors/, 21_error_analysis.py"),
    ("2.3 п.8 / 6.2", "Журнал експериментів у MLflow", "так", "18_experiment_log.py --mlflow → runs/mlruns"),
    ("2.4", "Власна вибірка цифрових ілюстрацій", "ні", "data/raw/custom/<художник>/ + 02_build_catalog.py --custom"),
]


def checklist():
    st = {
        "style": "так" if (RUNS / f"style_negatives_{DS}" / "metrics.json").exists() else "скрипт готовий, запуск — у тебе (WikiArt)",
        "copydays": "так" if (RUNS / "copydays" / "summary.md").exists() else "скрипт готовий, потрібні дані Copydays",
        "dino": "так" if (RUNS / f"dinov2_{DS}" / "baseline_metrics.json").exists() else "SSCD і CLIP — так; DINOv2 — скрипт готовий",
        "dinohead": "так" if (RUNS / f"dinov2_{DS}" / "head_metrics.json").exists() else "скрипт готовий",
        "errors": "так (52 помилки)" if (OUT / "ERRORS.md").exists() else "частково",
        "k10": "так" if (RUNS / f"k10_lightglue_{DS}" / "ksweep10.json").exists() else "скрипт готовий, запуск — у тебе (потрібні картинки)",
        "lg": "так" if (RUNS / f"k10_lightglue_{DS}" / "lightglue_pairs.parquet").exists() else "скрипт готовий, запуск — у тебе (потрібні картинки)",
        "sweep": "так" if (RUNS / f"head_sweep_{DS}" / "summary.csv").exists() else "скрипт готовий",
        "pg": "так" if (RUNS / f"pgvector_{DS}" / "metrics.json").exists() else "скрипт готовий",
        "ft": "так" if (RUNS / f"finetune_{DS}" / "metrics.json").exists() else "скрипт і ноутбук готові, потрібен GPU",
    }
    lines = ["# Відповідність методичці (розділи 3.9, 3.10, 6.2)", "", "| Пункт | Вимога | Стан | Де |", "|---|---|---|---|"]
    for a, b, c, d in CHECK:
        lines.append(f"| {a} | {b} | {c.format(**st)} | {d} |")
    (OUT / "CHECKLIST.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    os.chdir(ROOT)
    R = Report()
    R.lines += ["# Матеріали для розділу результатів курсової (задача А — пошук копій)", "",
                "Згенеровано `research/scripts/19_report.py` з `research/runs/`. Таблиці також у `tables/*.csv`, рисунки — `figures/*.png` (300 dpi).", ""]
    s_data(R)
    s_baselines(R)
    s_training(R)
    s_fusion(R)
    s_limits(R)
    s_scale(R)
    s_k10(R)
    (OUT / "REPORT.md").write_text("\n".join(R.lines), encoding="utf-8")
    checklist()
    print(f"-> {OUT}: {R.t} tables, {R.fig} figures")


if __name__ == "__main__":
    main()
