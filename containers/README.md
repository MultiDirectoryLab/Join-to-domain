# Контейнерные проверки mdjoin

Матрица включает Debian, Ubuntu, Fedora, Rocky Linux, AlmaLinux, CentOS Stream,
RHEL UBI, ALT Linux, Astra Linux SE и РЕД ОС.

Из корня репозитория запустите

```bash
python3 containers/matrix.py --keep mdjoin-test
```

В WSL, если сокет Docker доступен только root, укажите движок явно

```bash
python3 containers/matrix.py --keep mdjoin-test \
  --engine 'wsl.exe -d Ubuntu -u root -- docker'
```

Опция `--keep` оставляет остановленные контейнеры с именами вида
`mdjoin-test-debian`. Docker сохраняет журнал и код завершения. Для повторного
прогона в существующем контейнере используйте `docker start -a mdjoin-test-debian`.
Если нужен чистый прогон, укажите другой префикс. Без `--keep` контейнеры
удаляются после завершения.

Для запуска отдельных дистрибутивов перечислите их через пробел. Опция
`--image DISTRO=IMAGE` переопределяет образ. Например, для проверки РЕД ОС
на уже подготовленном локальном образе используйте
`--image redos=md-iptables-check-redos:prepared`.

Репозиторий подключается только для чтения. Тесты запускаются без привилегий
Docker, доступа к системным файлам хоста и паролей домена. Они проверяют Python
в пакетной среде дистрибутива. Полный цикл с systemd, PAM, SSSD и доменом
требует отдельного стенда.

Результаты доменных испытаний и запуск полного цикла описаны в [RESULTS.md](RESULTS.md).
