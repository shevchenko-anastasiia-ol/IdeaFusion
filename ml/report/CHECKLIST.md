# Відповідність методичці (розділи 3.9, 3.10, 6.2)

| Пункт | Вимога | Стан | Де |
|---|---|---|---|
| Крок 1 | Набір «оригінал → модифікації» 12 типів, розбиття за оригіналом/художником | так | runs/baselines_*, data/processed/artbench_v1 |
| Крок 1 | Складні негативи: той самий художник | так | dataset_meta.json |
| Крок 1 | Складні негативи: той самий стиль | так | 17_style_negatives.py |
| Крок 2 | pHash і dHash з віддзеркаленням, таблиця «тип → повнота» | так | Таблиця «Повнота за типами»; 12_local_baselines.py |
| Крок 3 / Е1 | SSCD на DISC21/Copydays проти опублікованого μAP | так | 15_copydays_eval.py; опубліковане — sscd-copy-detection/docs/Evaluation.md |
| Крок 3 / Е3 | SSCD / CLIP / DINOv2 × тип модифікації, частка «схожого стилю» | так | 16_dinov2_e3.py |
| Крок 4 | Проєкційна голова (triplet + InfoNCE), 5 seeds, криві навчання | так | runs/head_artbench_v1_5seeds; рис. кривих |
| Крок 4 | Голова над DINOv2 | так | 16_dinov2_e3.py --part head |
| Крок 5 / Е8 | Донавчання SSCD (layer3–4, InfoNCE+KoLeo) | так | 14_finetune_sscd.py, runs/finetune_artbench_v1 |
| Крок 5 | Контроль забування: μAP на DISC21/Copydays до і після донавчання | так | 15_copydays_eval.py з обома вагами |
| Крок 6 | SIFT + RANSAC, порівняння з ORB, залежність від K, картинка відповідностей | так | 12_local_baselines.py, 11 --part ksweep, explanations.png |
| Крок 6 | K = 10 кандидатів | так | 24_k10_lightglue.py --part k10 |
| Крок 6 | LightGlue замість SIFT | так | 24_k10_lightglue.py --part lightglue |
| Крок 4 | Підбір margin / τ і розміру виходу голови | так | 22_head_sweep.py |
| Крок 7 / Е4 | Логістична регресія і бустинг, абляції без А1/А3/А4, ваги | так | 11_fusion_analysis.py |
| Крок 7 / Е5 | Калібрування (ізотонічне), крива до/після, чесний ECE | так | 11_fusion_analysis.py --part calib |
| Крок 8 / Е6 | FAISS HNSW/IVF на 10 тис.–1 млн, recall відносно точного, пам'ять, час | так (синтетичний фон) | 13_ann_scale.py |
| Крок 8 / Е6 | pgvector (база сервісу) на тих самих даних | так | 23_pgvector_bench.py |
| Крок 9 | Сервіс: оцінка, зона, тип збігу, картинка пояснення, версії моделей | так | ml/service |
| Е2 | Повнота за 12 типами для А1, А2, А3 | так | Таблиці методів і ORB/SIFT |
| Е7 | Межі: малі фрагменти, пласкі роботи | так | 12_local_baselines.py (fragsweep, kpstats) |
| Е9 | Нові художники і типи модифікацій поза навчанням | так | розбиття за художником; колаж/скріншот лише в test |
| 2.3 п.7 | Аналіз 30–50 помилок з картинками | так (52 помилки) | report/ERRORS.md, figures/errors/, 21_error_analysis.py |
| 2.3 п.8 / 6.2 | Журнал експериментів у MLflow | так | 18_experiment_log.py --mlflow → runs/mlruns |
| 2.4 | Власна вибірка цифрових ілюстрацій | ні | data/raw/custom/<художник>/ + 02_build_catalog.py --custom |
