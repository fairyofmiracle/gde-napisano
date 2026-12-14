# Каверзные тестовые вопросы

Отдельный набор рядом с автотестом на 31 вопрос (`eval/test_questions.json`). Сам 31-вопросный набор и `scripts/eval_softline.py` не менялись.

## Как запустить

Базовый автотест (как раньше, на копии базы, живой стенд не трогает):

```
cd /opt/gde-napisano
/opt/gde-venv/bin/python scripts/eval_softline.py --docs data/docs --questions eval/test_questions.json --glossary data/glossary.tsv --out eval/run_YYYYMMDD
```

Каверзный набор (живой API, изолированные сессии `web-tricktest-*`):

```
cd /opt/gde-napisano
/opt/gde-venv/bin/python scripts/eval_tricky.py --base http://127.0.0.1 --questions eval/trick_questions.json --out eval/trick_run --cleanup
```

`--cleanup` удаляет только заявки и сессии этого прогона. Заявки 1–17 и 47–66 и разъяснения №1 и №3 не трогает.

Часть категорий: `--only P` или `--only P01,L07`.

Результаты: `eval/trick_run/trick_summary.md` и `trick_results.json`.
Копия набора и скрипта также лежит в `/workspace/iikuznitsa/work/gde-live-2026-12-04/eval/` и `scripts/eval_tricky.py`.
