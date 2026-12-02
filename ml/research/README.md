# ml/research — пошук копій зображень

Дослідницька частина ML-модуля IdeaFusion: дані, бейзлайни, навчання, оцінювання.
Загальний план — `../../../ML_PLAN.md`. Пакет `copydet` (у `src/`) згодом використовуватиме й сервіс.

## Середовище

Python 3.12 через [uv](https://docs.astral.sh/uv/). Якщо `uv` немає в PATH, запускайте як `py -m uv`.

```bash
py -m uv sync                      # етап 1: AugLy, Pillow, pandas, imagehash...
py -m uv sync --extra models       # етапи 2-4: torch (CPU), open_clip, faiss, opencv
py -m uv run pytest                # тести побудови датасету на синтетичних даних
```

На Windows замість `python-magic` ставиться `python-magic-bin`: без libmagic AugLy зависає на імпорті.

## Етап 1: датасет

```bash
# 1. Джерела (ArtBench-10, лише суспільне надбання, 46 тис. робіт, ~1,5 ГБ)
py -m uv run python scripts/01_download.py artbench-pd
#    необов'язково: WikiArt з мітками стилю (усього 34 ГБ, беремо частину)
py -m uv run python scripts/01_download.py wikiart --max-shards 5

# 2. Спільний каталог (+ власні роботи: data/raw/custom/<художник>/<файл>)
py -m uv run python scripts/02_build_catalog.py [--custom data/raw/custom]

# 3. Швидка перевірка на малому обсязі, потім повний набір
py -m uv run python scripts/03_build_dataset.py --n-originals 60 --name smoke
py -m uv run python scripts/03_build_dataset.py --config configs/dataset.yaml

# 4. Сітка прикладів для перевірки очима і для пояснювальної записки
py -m uv run python scripts/04_preview_dataset.py data/processed/artbench_v1
```

Офіційний сервер ArtBench (`artbench.eecs.berkeley.edu`) віддає 404, тому береться дзеркало
`alfredplpl/artbench-pd-256x256` на Hugging Face (256×256, мітки художника, без міток стилю).
Мітки стилю для негативів «той самий стиль» дає WikiArt.

### Що виходить (`data/processed/<name>/`)

| Файл | Зміст |
|---|---|
| `originals.parquet` | еталонні роботи: `image_id, path, split, artist, style, phash, phash_mirror` |
| `queries.parquet` | модифікації (`original_id`, `aug_type`, `params` у JSON) і складні негативи (`is_negative`, `negative_kind`: `same_artist` / `same_style`, `original_id` порожній) |
| `distractors.parquet` | сторонні роботи: тло для колажів і «шум» в індексі |
| `dataset_meta.json` | конфіг, версії, підсумкова статистика |

12 типів модифікацій (`src/copydet/augment.py`): `jpeg, resize, crop, hflip, rotate, color,
filter, text_overlay, watermark, screenshot, collage, fragment`.

Правила з розділу 1.4.3 перевіряються під час кожної збірки:
- розбиття за художником;
- `collage` і `screenshot` трапляються лише в `test`;
- негативи, що є майже-дублікатами оригіналу за pHash, відкидаються;
- кожен запит детермінований (seed + id), тож `params` повністю описують модифікацію.

## Етап 2: протокол оцінювання і бейзлайни

```bash
py -m uv sync --extra models
curl -L -o data/weights/sscd_disc_mixup.torchscript.pt https://dl.fbaipublicfiles.com/sscd-copy-detection/sscd_disc_mixup.torchscript.pt
py -m uv run python scripts/05_eval_baselines.py --dataset data/processed/artbench_v1
```

Протокол (`src/copydet/evaluation.py`):
- **Індекс на спліт** складається з оригіналів цього спліта та всіх дистракторів.
- **Запити** — модифікації (у кожної один правильний оригінал) і складні негативи (без правильної відповіді).
- **μAP** — офіційна метрика DISC21: усі передбачення всіх запитів ранжуються разом.
- **Повнота при точності ≥ 0,99** — загальна і для кожного типу модифікації. Поріг підбирається на val і переноситься на test.
- **Частка хибних збігів на складних негативах (FPR)** — при P ≥ 0,99 і при повноті 80%. Якщо повноти 80% метод не досягає, у звіті «—».
- **ROC-AUC** «правильно знайдена копія vs складний негатив» і **мс на зображення** (CPU).

Варіант `+norm` — нормалізація оцінки з SSCD: від схожості віднімається схожість до найближчої
фонової роботи (2000 робіт каталогу, яких немає в датасеті).

Ембединги кешуються в `data/embeddings/<dataset>/`, результати пишуться в `runs/baselines_<dataset>/`
(`summary.md`, `per_type.csv`, `per_type.png`, `metrics.json`).

## Етап 3: проєкційна голова над замороженим SSCD

```bash
py -m uv run python scripts/06_embed_train.py     # ~40 хв на CPU: 3,7 тис. зображень x 6 переглядів
py -m uv run python scripts/07_train_head.py      # хвилини: 3 варіанти x 3 seeds
```

- **Дані** (`06`): train-оригінали, train-негативи й до 2 000 робіт художників, яких немає у val/test (без
  дистракторів і фонового набору). На кожне зображення чиста версія й 5 модифікацій лише навчальних типів.
- **Голова** (`src/copydet/head.py`): залишкова, `normalize(x + MLP(x))`; останній шар ініціалізовано нулями,
  тому на старті вона збігається з SSCD.
- **Батчі**: семплер за художником кладе в батч кілька робіт кожного художника, тож негативами в InfoNCE
  стають роботи тієї ж руки чи серії. Абляція: випадкові батчі.
- **Вибір епохи** — на val за повнотою при ≤ 1% хибних звинувачень; test оцінюється з порогами з val.
- Колажі й скріншоти в навчання не потрапляють, тому test показує, чи збереглася стійкість SSCD.

Результати: `runs/head_<dataset>/summary.md` (середнє ± std за seeds), ваги — `runs/head_<dataset>/<variant>/seed<k>/head.pt`.

## Етап 4: ключові точки, злиття сигналів, калібрування

```bash
py -m uv run python scripts/08_pair_features.py   # ~30 хв: ознаки пар «запит — кандидат» для train/val/test
py -m uv run python scripts/09_fusion.py          # хвилини: моделі злиття, абляція, калібрування, звіт
```

- **Кандидати** — топ-5 за SSCD+norm.
- **Ознаки пари** (`08`):
  - SSCD (сирий і нормалізований);
  - відрив від другого кандидата;
  - ранг;
  - pHash з урахуванням дзеркала;
  - CLIP;
  - SIFT + RANSAC (`src/copydet/keypoints.py`): кількість inliers, їхня частка, покриття сітки 8×8 окремо по центру. Покриття центру відрізняє справжню копію від збігу лише по спільній рамці серії. Вироджені перетворення (масштаб поза [0,1; 10]) відкидаються.
- **Злиття** (`src/copydet/fusion.py`):
  - логістична регресія або градієнтний бустинг, навчання на train;
  - ізотонічне калібрування на val;
  - зони ризику: поріг з val за часткою хибних звинувачень, але не нижче апріорних меж (червона P ≥ 0,5, жовта P ≥ 0,1).
- **Вибір моделі**: найпростіша серед тих, що в межах 0,002 від найкращої за val.
- **Звіт**: `runs/fusion_<dataset>/summary.md`, `reliability.png`, `explanations.png`.

## Етап 5: експорт моделі для сервісу

```bash
py -m uv run python scripts/10_export_model.py --version v1
```

Пише в `ml/models/v1/`:
- модель злиття та пороги;
- фонові ембединги;
- `manifest.json` з sha256 усіх файлів і метриками test;
- `MODEL_CARD.md`.

Ваги SSCD у git не потрапляють: їх завантажує `ml/models/download_weights.py`.

DISC21 і Copydays завантажуються вручну (DISC21 потребує прийняття ліцензії на сайті Meta AI);
вони знадобляться на етапі 2 для перевірки відтворення SSCD і контролю «забування».

## Етап 6: доповнення за методичкою (скрипти 11–19)

Жоден із цих скриптів не змінює `ml/models/` і сервіс: вони лише читають збережені дані й пишуть у `runs/`.

| Скрипт | Пункт методички | Де виконується | Результат |
|---|---|---|---|
| `11_fusion_analysis.py --part all` | крок 7, Е4, Е5 | CPU, хвилина | `runs/analysis_<dataset>/`: чесний ECE (крос-валідація), крива до/після калібрування, bootstrap-інтервали за художниками, абляції «без А1/А3/А4», permutation importance, ваги LR, залежність від K |
| `12_local_baselines.py --part dhash/orb/kpstats/fragsweep/eval/report` | кроки 2, 6, Е7 | CPU, ~20 хв; `--budget` дозволяє рахувати частинами | `runs/local_<dataset>/`: dHash, ORB проти SIFT, межі для малих фрагментів і пласких робіт |
| `13_ann_scale.py` | крок 8, Е6 | CPU, ~30 хв, 7 ГБ RAM для 1 млн | `runs/ann_<dataset>/`: HNSW / IVF / IVF-PQ проти точного пошуку на 10 тис. – 1 млн |
| `14_finetune_sscd.py` | крок 5, Е8 | **GPU** (Colab/Kaggle); `--smoke` — перевірка коду на CPU | `runs/finetune_<dataset>/`: донавчений SSCD (TorchScript), криві, таблиця «з коробки → голова → донавчання» |
| `15_copydays_eval.py` | Е1, контроль забування | GPU або CPU | `runs/copydays/` |
| `16_dinov2_e3.py --part embed/baseline/trainviews/head/e3/report` | кроки 3–4, Е3 | `e3` — CPU без torch; решта — GPU бажано | `runs/dinov2_<dataset>/` |
| `17_style_negatives.py` | крок 1, протокол 2.3 п.5 | CPU; потрібен WikiArt з мітками стилю | `runs/style_negatives_<dataset>/` |
| `18_experiment_log.py [--mlflow]` | 2.3 п.8, чек-лист 6.2 | CPU | `runs/experiments.csv`, `runs/mlruns/mlflow.db` |
| `19_report.py` | оформлення | CPU | `ml/report/`: таблиці й рисунки українською, `CHECKLIST.md` |
| `22_head_sweep.py` | крок 4 | CPU, ~15 хв | `runs/head_sweep_<dataset>/`: τ, margin, розмір виходу голови, 3 seeds |
| `23_pgvector_bench.py --dsn ...` | крок 8, Е6 | CPU + Postgres з pgvector | `runs/pgvector_<dataset>/`: HNSW і IVFFlat у базі сервісу |
| `24_k10_lightglue.py --part k10/lightglue/report` | крок 6 | CPU; потрібні картинки; LightGlue — `--with kornia` | `runs/k10_lightglue_<dataset>/`: K = 1–10, LightGlue проти SIFT |

Проєкційна голова на 5 seeds (як у методичці): `py -m uv run python scripts/07_train_head.py --seeds 0 1 2 3 4 --out-suffix _5seeds`.

GPU-кроки зібрано в `notebooks/finetune_sscd_colab.ipynb`; архів для Google Drive створює
`py -m uv run python scripts/make_colab_bundle.py`. MLflow ставиться лише для однієї команди й не змінює `uv.lock`:

```bash
py -m uv run --with mlflow python scripts/18_experiment_log.py --mlflow
py -m uv run --with mlflow mlflow ui --backend-store-uri sqlite:///runs/mlruns/mlflow.db
```
