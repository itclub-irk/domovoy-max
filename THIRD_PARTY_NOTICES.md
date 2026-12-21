# Сторонние компоненты

## Русский словарь LDNOOBW

Файл `backend/app/seed/profanity_ru.txt` основан на `ru` из [LDNOOBW/List-of-Dirty-Naughty-Obscene-and-Otherwise-Bad-Words](https://github.com/LDNOOBW/List-of-Dirty-Naughty-Obscene-and-Otherwise-Bad-Words).

- Copyright 2012–2020 Shutterstock, Inc.
- Лицензия: [Creative Commons Attribution 4.0 International](https://creativecommons.org/licenses/by/4.0/).
- Зафиксированный upstream commit: `5faf2ba42d7b1c0977169ec3611df25a3c08eb13`.
- Изменение проекта: к 151 записи upstream добавлена одна словоформа для регрессионного покрытия bypass-фильтра.
- Копия лицензии: `third_party/licenses/LDNOOBW-CC-BY-4.0.txt`.

## IBM Plex Sans и IBM Plex Mono

Frontend получает шрифты через npm-пакеты `@fontsource/ibm-plex-sans` и `@fontsource/ibm-plex-mono`; собранный frontend включает файлы шрифтов.

- Copyright 2019 IBM Corp. — IBM Plex Sans.
- Copyright 2017 IBM Corp. — IBM Plex Mono.
- Лицензия: SIL Open Font License 1.1.
- Копии: `third_party/licenses/IBM-Plex-Sans-OFL-1.1.txt` и `IBM-Plex-Mono-OFL-1.1.txt`.

## maxapi

Backend использует [love-apples/maxapi](https://github.com/love-apples/maxapi) под MIT License. Зависимость устанавливается из PyPI и не копируется в исходное дерево проекта. Версия зафиксирована в `backend/requirements.txt`.

## Сертификаты НУЦ Минцифры

`backend/certs/` содержит публичные CA-сертификаты для TLS-подключения к MAX Bot API. Приватных ключей в этих файлах нет.

- Russian Trusted Root CA — SHA-256 файла: `e4370c9b6b540f063ba1829222d2d6041cbb0bfc5d001ee6bbb97620914594dc`.
- Russian Trusted Sub CA 2024 — SHA-256 файла: `a2268b2e9eceb0766f79a3e79cafaa91e6cb68d1de5fe023263260031c89452e`.

Актуальность сертификатов и официальные источники необходимо проверять через портал [gu-st.ru](https://gu-st.ru/). Эти сертификаты не переводятся под AGPL и сохраняют статус публичных сертификатов их издателя.

## Менеджеры зависимостей

Python- и npm-зависимости устанавливаются из их upstream-репозиториев и сохраняют собственные лицензии. Основные семейства: MIT, BSD-2/3-Clause, Apache-2.0, PSF-2.0, MPL-2.0, LGPL-3.0-only, ISC, OFL-1.1 и CC-BY-4.0. Точные версии npm зафиксированы в `frontend-app/package-lock.json`; прямые Python-зависимости перечислены в `backend/requirements.txt`.
