# Проверка Сатори из чистой рабочей копии

Все команды выполняются из корня одной ревизии. Базовые инструменты — Python 3.12, uv,
Git, для проверки Apple-клиентов также Mac с Apple Silicon, Xcode и SDK симулятора iOS.
При первой сборке нужны загрузки публичных зависимостей. Личный профиль, ключи модели,
архивы прежних выпусков, аккаунты и доступ к VPS не требуются.

## Ядро и интеграции

```sh
uv sync --frozen --all-groups --no-editable --reinstall-package satori-core
sh .codex/satori-quality.sh full
QT_QPA_PLATFORM=offscreen uv run --no-sync --with cryptography==46.0.3 \
  python -m pytest deployment/source-trial deployment/mobile-linux
```

Первый набор выполняет Ruff, mypy и pytest ядра. Скрипт использует отдельное окружение
в кэше uv-проверок и работает без сети, поэтому зависимости нужно предварительно получить.
Второй набор проверяет сборку iOS, шлюз HTTPS, синтетические диалоги и календарь,
сверку повторов, обе поддержанные версии ядра и откат службы. Он не загружает данные
владельца. Для проверки миграций используйте новый приватный каталог.

```sh
mkdir -p var
trial="$(mktemp -d "$PWD/var/bootstrap.XXXXXXXX")"
export SATORI_DATABASE_URL="sqlite+pysqlite:///$trial/core.db"
export SATORI_SOURCE_POLICY_DIRECTORY="$trial/policy"
uv run --no-sync alembic upgrade head
uv run --no-sync satori bootstrap
unset SATORI_DATABASE_URL SATORI_SOURCE_POLICY_DIRECTORY
```

## Mac

```sh
uv pip install --python .venv/bin/python pyinstaller==6.22.3
mkdir -p var
out="$(mktemp -d "$PWD/var/mac.XXXXXXXX")"
.venv/bin/python -m satori.desktop.package --repository-directory "$PWD" \
  --destination "$out/Satori.app"
python3.12 deployment/macos/check_bundle.py "$out/Satori.app"
"$out/Satori.app/Contents/Resources/places-native/SatoriPlaces" --self-test
```

Проверка сверяет локальную подпись и запускает встроенный рабочий процесс с новым
временным профилем. Самопроверка поиска мест выполняет синтетические сценарии без
сетевого запроса к MapKit. Проверки не активируют личность и не устанавливают приложение. Сборка
без отдельно проверенного SDK Telegram не доказывает готовность реального Telegram.

Для проверки комплектации с Telegram используйте отдельный новый каталог вывода
и добавьте к команде упаковки `--telegram-sdk-directory "$TELEGRAM_SDK"`
и `--reviewed-telegram-replies`. Нужен проверенный SDK 1.8.67 с библиотекой
и лицензиями. Не помещайте его в Git. Сохраните ревизию исходников, хеш
исполняемого файла и манифест сборки рядом с локальной квитанцией проверки.

## iPhone

```sh
swift test --package-path clients/ios --scratch-path "$PWD/var/swift"
bash clients/ios/scripts/check-calendar-coordinator.sh
bash clients/ios/scripts/check-photo-model.sh
clients/ios/scripts/Open-Satori.command build
```

Режим `build` проверяет подпись приложения для симулятора и выводит путь к нему.
Для ручного сценария `clients/ios/scripts/Open-Satori.command live-free` запускает
симулятор и локальную демонстрацию с вымышленными источниками. Проверка реального
телефона с выключенным Mac и перенос ключей в эти команды не входят.

На отдельном тестовом симуляторе можно запустить весь набор Xcode. Укажите его
идентификатор в `DEVICE_ID`. В CI с параметром `-only-testing:SatoriTests` выполняются
тесты приложения, включая потерю ответа и восстановление без второго запроса на запись.
Следующая команда также запускает тесты интерфейса.

```sh
xcodebuild test -project clients/ios/Satori.xcodeproj -scheme Satori \
  -destination "platform=iOS Simulator,id=$DEVICE_ID" -parallel-testing-enabled NO \
  -derivedDataPath "$PWD/var/ios-tests"
```

## Linux

```sh
python3.12 deployment/mobile-linux/build_release.py . var/wheels var/server.tar.gz --download
python3.12 deployment/mobile-linux/build_release.py . var/wheels var/repeat.tar.gz
cmp var/server.tar.gz var/repeat.tar.gz
```

Сборщик читает исходники и файлы службы из одного коммита HEAD. Для Python 3.12 на
Linux x86_64 список колёс хранится в `deployment/mobile-linux/linux-wheels.txt`.
URL и SHA-256 берутся из `uv.lock`, установщик pip закреплён отдельной контрольной
суммой. Флаг `--download` загружает отсутствующие файлы. Неожиданная контрольная сумма
останавливает сборку. В архиве есть `SOURCE.json` с ревизией и `SHA256SUMS`.

В CI за распаковкой следует проверка состава, локальная установка зависимостей без
сети и испытание старта и перезапуска на Ubuntu. На Mac можно проверить жизненный
цикл временной службы через `uv run --no-sync python deployment/mobile-linux/smoke.py
--repository "$PWD" --socketpair`. Эта проверка не запускает systemd.

Служба тестовых подключений использует календарный режим. Её комплект собирается
из 21 проверенного файла текущего ядра. Перед подготовкой копии проверяется всё
дерево `code` из старого комплекта (529 файлов) или нового (531 файл). Значения
в `deployment/source-trial/core-layouts.sha256` — SHA-256 перечня строк
`<sha256>  <путь относительно code>\n`, отсортированных по пути. Изменение состава
ядра требует повторной сверки отпечатка с проверенным архивом. Ссылки, посторонние
файлы ядра и несовпадение контрольных сумм останавливают подготовку. Для старой
основы отдельно сверяются 19 замен и отсутствие двух новых файлов. Работа с личными
аккаунтами и действующей службой проводится отдельно.

## Происхождение исходников

Исходная ревизия `e094681` продолжает `41aa819`. В исходном снимке совпали все
1116 сопоставленных файлов ядра, миграций, тестов и конфигурации рабочей версии.
В старом корневом дереве все 923 файла исходников, миграций и тестов имели
соответствующие пути в кандидате. При сравнении после исправления карточки
79 отличались по содержимому. Старое дерево сохранено для сверки истории.

Сверены [PR № 2](https://github.com/Win4ez-ru/Satori/pull/2) (`1e9bce3`) и
[PR № 3](https://github.com/Win4ez-ru/Satori/pull/3) (`80d3c2e`). Сохранены
совместимость с SQLite, изолированные сообщения о звонках и более свежие изменения
распознавания договорённостей и привязки тома. Для CI использовано разделение
тестовых модулей из PR № 3. Код отдельной ветки компаньона остаётся кандидатом
для следующей проверки характера и памяти. Слияние PR и публикация не выполнялись.
