"""Діаграми для пояснювальної записки: рис. 1.1, 2.3, 2.4, 3.1, 3.2, 3.6, 3.7, 4.1.

Запуск (з каталогу ml):  python report/make_report_figures.py
Результат:               report/figures/report/fig_*.png

Числа для рис. 3.2 і 3.7 читаються з результатів експериментів
(research/runs/...); якщо файлів немає, використовуються ті самі значення,
що наведено в записці. Решта чисел — з таблиць записки або з джерела [8].
"""
import json
from pathlib import Path

import logging

import matplotlib

matplotlib.use("Agg")
logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.colors import ListedColormap

ROOT = Path(__file__).resolve().parents[1]          # каталог ml
RUNS = ROOT / "research" / "runs"
OUT = ROOT / "report" / "figures" / "report"
OUT.mkdir(parents=True, exist_ok=True)

DPI = 220
BLUE, ORANGE, TEAL = "#267fde", "#f37533", "#00b894"
GRID, AXIS, TEXT = "#e6e6e6", "#808080", "#555555"

plt.rcParams.update({
    "font.family": "DejaVu Sans", "font.size": 10,
    "axes.edgecolor": AXIS, "axes.labelcolor": "#333333",
    "xtick.color": TEXT, "ytick.color": TEXT,
    "axes.spines.top": False, "axes.spines.right": False,
    "axes.axisbelow": True,
})


def num(x, d=3):
    """Число з десятковою комою: 0.964 -> '0,964'."""
    return f"{x:.{d}f}".replace(".", ",")


def thousands(n):
    """5400 -> '5 400' (нерозривний пробіл)."""
    return f"{n:,}".replace(",", " ")


def ygrid(ax):
    ax.grid(axis="y", color=GRID, linewidth=0.8)


def save(fig, name):
    fig.savefig(OUT / name, dpi=DPI)
    plt.close(fig)
    print("saved", OUT / name)


def load_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ---------- Рис. 1.1 – опубліковані результати на DISC21 [8] ----------
def fig_1_1():
    labels = ["DINO\n(загальний)", "SSCD", "Lyakaap*", "S-square*", "BoT\n(YOLO+Stretch)",
              "SSCD\n+ норм.", "CopyNCE\n+ норм.", "CopyNCE\n(матчер)"]
    muap = [20.0, 61.5, 64.3, 66.4, 71.5, 72.5, 72.6, 88.7]
    rp90 = [6.8, 38.3, 56.6, None, 62.9, 63.1, 68.4, 83.9]
    dark, light = "#4a6f95", "#aabfd4"
    with plt.rc_context({"font.family": ["Times New Roman", "Liberation Serif", "DejaVu Serif"],
                         "font.size": 12, "axes.edgecolor": "black",
                         "xtick.color": "black", "ytick.color": "black"}):
        fig, ax = plt.subplots(figsize=(9.2, 4.2), layout="constrained")
        x = np.arange(len(labels))
        w = 0.38
        ax.axvspan(x[-1] - 0.5, x[-1] + 0.5, color="#f3e9db", zorder=0)
        ax.text(x[-1], 101, "попарна верифікація", ha="center", va="bottom", style="italic", fontsize=11)
        ax.bar(x - w / 2, muap, w, color=dark, label="μAP, %", zorder=2)
        for i, v in enumerate(rp90):
            if v is None:
                ax.plot([x[i] + w / 2 - 0.06, x[i] + w / 2 + 0.06], [2, 2], color="black", lw=0.8)
            else:
                ax.bar(x[i] + w / 2, v, w, color=light, zorder=2, label="RP90, %" if i == 0 else None)
        for i, v in enumerate(muap):
            ax.text(x[i] - w / 2, v + 1, num(v, 1), ha="center", va="bottom", fontsize=11)
        for i, v in enumerate(rp90):
            if v is not None:
                ax.text(x[i] + w / 2, v + 1, num(v, 1), ha="center", va="bottom", fontsize=11)
        ax.set_xticks(x, labels)
        ax.set_ylim(0, 108)
        ax.set_xlim(-0.8, len(labels) - 0.4)
        ax.set_ylabel("%")
        ax.grid(axis="y", color=GRID, linewidth=0.8)
        ax.legend(loc="upper left", frameon=False)
        save(fig, "fig_1_1_disc21.png")


# ---------- Рис. 2.3 – склад вибірок і баланс класів (табл. 2.4) ----------
def fig_2_3():
    splits = ["train", "val", "test"]
    copies = [5400, 3000, 3600]
    negs = [845, 292, 287]
    fig, (a, b) = plt.subplots(1, 2, figsize=(7.2, 2.7), layout="constrained",
                               gridspec_kw={"width_ratios": [1.3, 1]})
    x = np.arange(3)
    w = 0.36
    a.bar(x - w / 2 - 0.01, copies, w, color=BLUE, label="копії")
    a.bar(x + w / 2 + 0.01, negs, w, color=ORANGE, label="складні негативи")
    for i in range(3):
        a.text(x[i] - w / 2, copies[i] + 60, thousands(copies[i]), ha="center", va="bottom", fontsize=9)
        a.text(x[i] + w / 2, negs[i] + 60, str(negs[i]), ha="center", va="bottom", fontsize=9)
    a.set_xticks(x, splits)
    a.set_ylim(0, 6200)
    a.set_ylabel("кількість запитів")
    a.set_title("Склад вибірок", fontsize=10)
    a.legend(frameon=False, loc="upper right", fontsize=9)
    ygrid(a)
    ratio = [c / n for c, n in zip(copies, negs)]
    b.bar(x, ratio, 0.5, color=BLUE)
    for i, r in enumerate(ratio):
        b.text(x[i], r + 0.15, f"{num(r, 1)} : 1", ha="center", va="bottom", fontsize=9)
    b.set_xticks(x, splits)
    b.set_ylim(0, 15)
    b.set_yticks(range(0, 15, 2))
    b.set_ylabel("копій на один негатив")
    b.set_title("Баланс класів", fontsize=10)
    ygrid(b)
    save(fig, "fig_2_3_splits.png")


# ---------- Рис. 2.4 – кількість копій за типами і вибірками ----------
def fig_2_4():
    types = ["JPEG", "розмір", "обрізання", "поворот", "віддзерк.", "кольори", "фільтр",
             "текст", "вод. знак", "фрагмент", "колаж", "скріншот"]
    rows = ["train", "val", "test"]
    # 0 — немає, 1 — train (очікувано ≈540), 2 — val/test (300)
    grid = np.array([[1] * 10 + [0, 0], [2] * 10 + [0, 0], [2] * 12])
    text = [["≈540"] * 10 + ["—", "—"], ["300"] * 10 + ["—", "—"], ["300"] * 12]
    cmap = ListedColormap(["white", "#3d8ce6", "#9fc8f5"])
    fig, ax = plt.subplots(figsize=(7.4, 2.1), layout="constrained")
    ax.pcolormesh(grid, cmap=cmap, vmin=0, vmax=2, edgecolors="white", linewidth=2)
    for r in range(3):
        for c in range(12):
            col = "white" if grid[r, c] == 1 else "#222222"
            ax.text(c + 0.5, r + 0.5, text[r][c], ha="center", va="center", fontsize=8.5, color=col)
    ax.set_xticks(np.arange(12) + 0.5, types, rotation=35, ha="right", fontsize=8.5)
    ax.set_yticks(np.arange(3) + 0.5, rows)
    ax.invert_yaxis()
    for s in ax.spines.values():
        s.set_visible(False)
    save(fig, "fig_2_4_types.png")


# ---------- Рис. 3.1 – окремі методи та інтегральна оцінка (табл. 3.1) ----------
def fig_3_1():
    names = ["pHash", "CLIP + норм.", "DINOv2 + норм.", "SSCD + норм.", "Інтегральна оцінка"]
    vals = [0.577, 0.463, 0.478, 0.812, 0.964]
    fig, ax = plt.subplots(figsize=(6.4, 2.6), layout="constrained")
    y = np.arange(len(names))
    ax.barh(y, vals, 0.55, color=BLUE)
    for i, v in enumerate(vals):
        ax.text(v + 0.01, i, num(v), va="center", fontsize=9)
    ax.set_yticks(y, names)
    ax.invert_yaxis()
    ax.set_xlim(0, 1.08)
    ax.set_xlabel("повнота при 1 % хибних спрацювань (test)")
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    save(fig, "fig_3_1_methods.png")


# ---------- Рис. 3.2 – вплив кількості кандидатів K ----------
def fig_3_2():
    data = load_json(RUNS / "k10_lightglue_artbench_v1" / "ksweep10.json")
    ks = list(range(1, 11))
    if data:
        recall = [data[str(k)]["recall_oracle"] for k in ks]
        in_cand = [data[str(k)]["original_in_candidates"] for k in ks]
        lat = [data[str(k)]["latency_ms_est"] for k in ks]
    else:
        recall = [0.960, 0.963, 0.964, 0.964, 0.964, 0.965, 0.965, 0.966, 0.966, 0.966]
        in_cand = [0.972, 0.981, 0.984, 0.985, 0.986, 0.988, 0.988, 0.989, 0.990, 0.991]
        lat = [177 + 51 * (k - 1) for k in ks]
    fig, (a, b) = plt.subplots(1, 2, figsize=(7.0, 2.6), layout="constrained")
    a.plot(ks, recall, "-o", color=BLUE, ms=4, label="повнота (поріг з test)")
    a.plot(ks, in_cand, "-o", color=ORANGE, ms=4, label="оригінал серед кандидатів")
    a.axvline(5, color="#999999", ls="--", lw=1)
    a.set_xticks(ks)
    a.set_xlabel("K")
    a.set_ylim(0.955, 0.995)
    a.set_title("Якість", fontsize=10)
    a.legend(frameon=False, fontsize=8, loc="center right")
    ygrid(a)
    a.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: num(v, 2)))
    b.bar(ks, lat, 0.6, color=[ORANGE if k == 5 else BLUE for k in ks])
    for k in (5, 10):
        b.text(k, lat[k - 1] + 8, f"{lat[k - 1]:.0f}", ha="center", va="bottom", fontsize=9)
    b.set_xticks(ks)
    b.set_xlabel("K")
    b.set_ylabel("мс на зображення")
    b.set_title("Оцінений час", fontsize=10)
    ygrid(b)
    save(fig, "fig_3_2_k.png")


# ---------- Рис. 3.6 – SIFT і LightGlue ----------
def fig_3_6():
    groups = ["Усього", "Колаж", "Скріншот", "Фрагмент"]
    sift = [0.93, 0.92, 0.92, 0.94]
    lg = [0.70, 0.69, 0.62, 0.79]
    fig, ax = plt.subplots(figsize=(6.4, 2.6), layout="constrained")
    x = np.arange(4)
    w = 0.36
    ax.bar(x - w / 2 - 0.01, sift, w, color=BLUE, label="SIFT + RANSAC (у конвеєрі)")
    ax.bar(x + w / 2 + 0.01, lg, w, color=ORANGE, label="DISK + LightGlue + RANSAC")
    for i in range(4):
        ax.text(x[i] - w / 2, sift[i] + 0.01, num(sift[i], 2), ha="center", va="bottom", fontsize=9)
        ax.text(x[i] + w / 2, lg[i] + 0.01, num(lg[i], 2), ha="center", va="bottom", fontsize=9)
    ax.set_xticks(x, groups)
    ax.set_ylim(0, 1.15)
    ax.set_ylabel("повнота при 1 % хибних")
    ax.legend(frameon=False, ncol=2, loc="upper left", fontsize=9)
    ygrid(ax)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: num(v, 1)))
    save(fig, "fig_3_6_lightglue.png")


# ---------- Рис. 3.7 – v1 і донавчений SSCD ----------
def fig_3_7():
    data = load_json(RUNS / "fusion_artbench_v1_ft" / "comparison.json")
    if data:
        v1, ft = data["test"]["v1 (deployed)"], data["test"]["fine-tuned SSCD"]
        honest = [100 * v1["yellow_or_red_honest"], 100 * ft["yellow_or_red_honest"]]
        red = [100 * v1["red_copies"], 100 * ft["red_copies"]]
    else:
        honest, red = [6.6, 2.4], [96.8, 95.3]
    names = ["v1 (SSCD\nз коробки)", "донавчений\nSSCD"]
    fig, (a, b) = plt.subplots(1, 2, figsize=(6.8, 2.5), layout="constrained")
    for ax, vals, lim, title in ((a, honest, (0, 8), "Роботи того самого художника\nу жовтій/червоній зоні, %"),
                                 (b, red, (90, 100), "Копії у червоній зоні, %")):
        ax.bar([0, 1], vals, 0.55, color=[BLUE, TEAL])
        for i, v in enumerate(vals):
            ax.text(i, v + (lim[1] - lim[0]) * 0.02, num(v, 1), ha="center", va="bottom", fontsize=9)
        ax.set_xticks([0, 1], names)
        ax.set_ylim(*lim)
        ax.set_title(title, fontsize=9.5)
        ygrid(ax)
    save(fig, "fig_3_7_finetuned.png")


# ---------- Рис. 4.1 – матриці плутанини ----------
def fig_4_1():
    mats = [("Поріг з val (S ≥ 0,2)", [[3488, 112], [9, 278]]),
            ("Червона зона (S ≥ 0,5)", [[3485, 115], [4, 283]])]
    rows = ["справжня\nкопія", "робота того\nсамого художника"]
    cols = ["оцінено\n«копія»", "оцінено\n«не копія»"]
    cmap = ListedColormap(["#f7f9fd", "#2e82e0"])
    fig, axes = plt.subplots(1, 2, figsize=(7.4, 3.0), layout="constrained")
    for ax, (title, m) in zip(axes, mats):
        m = np.array(m)
        share = m / m.sum(axis=1, keepdims=True)
        ax.imshow((share > 0.5).astype(int), cmap=cmap, vmin=0, vmax=1)
        for r in range(2):
            for c in range(2):
                col = "white" if share[r, c] > 0.5 else "#222222"
                ax.text(c, r, f"{thousands(m[r, c])}\n({num(100 * share[r, c], 1)} %)",
                        ha="center", va="center", fontsize=10, color=col)
        ax.set_xticks([0, 1], cols)
        ax.set_yticks([0, 1], rows)
        ax.set_title(title, fontsize=10)
        for s in ax.spines.values():
            s.set_visible(False)
    save(fig, "fig_4_1_confusion.png")


if __name__ == "__main__":
    fig_1_1()
    fig_2_3()
    fig_2_4()
    fig_3_1()
    fig_3_2()
    fig_3_6()
    fig_3_7()
    fig_4_1()
