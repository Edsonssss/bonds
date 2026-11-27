# Сертификаты НУЦ Минцифры для TLS-проверки MOEX

С апреля 2026 сертификаты `*.moex.com` выпускаются НУЦ Минцифры:

```
*.moex.com  ←  Russian Trusted Sub CA  ←  Russian Trusted Root CA (корневой, самоподписанный)
```

Эти файлы нужны там, где сертификаты Минцифры не входят в системное хранилище
доверия (GitHub Actions runner, свежие Linux-контейнеры и т. п.):

| Файл | SHA-256 отпечаток |
| --- | --- |
| `russian_trusted_root_ca.crt` | `D2:6D:2D:02:31:B7:C3:9F:92:CC:73:85:12:BA:54:10:35:19:E4:40:5D:68:B5:BD:70:3E:97:88:CA:8E:CF:31` |
| `russian_trusted_sub_ca.crt` | `21:55:78:50:36:C9:00:DB:B5:F1:BB:2A:15:69:C8:0C:55:59:5B:D6:BF:94:86:7A:29:BB:DD:BC:7D:88:A3:F2` |

Корневой сертификат получен из цепочки TLS, отданной самим сервером
`iss.moex.com`, отпечаток сверён с независимыми публикациями; актуальные копии
всегда доступны на официальной странице `https://www.gosuslugi.ru/crt`
(«сертификаты для Linux») — при обновлении файлов сверяйте отпечатки:

```bash
openssl x509 -in russian_trusted_root_ca.crt -noout -fingerprint -sha256
```

## Установка

```bash
sudo mkdir -p /usr/local/share/ca-certificates/russian-trusted
sudo cp russian_trusted_root_ca.crt russian_trusted_sub_ca.crt \
  /usr/local/share/ca-certificates/russian-trusted/
sudo update-ca-certificates
```

В GitHub Actions это делает шаг «Trust Russian Trusted Root CA (MOEX TLS)» в
`.github/workflows/update.yml` перед запуском `scripts/fetch_bonds.py`.
Для разового запуска без изменения системного хранилища:

```bash
cat /etc/ssl/certs/ca-certificates.crt \
    certs/russian_trusted_root_ca.crt \
    certs/russian_trusted_sub_ca.crt > /tmp/bundle.crt
SSL_CERT_FILE=/tmp/bundle.crt python scripts/fetch_bonds.py
```

Крайний вариант `--insecure` (полностью отключает проверку TLS) остаётся
в скрипте только для диагностики — использовать его на постоянной основе
не рекомендуется.

## Авто-фолбэк в скрипте

Начиная с версии со «SSL-авто-фолбэком» `scripts/fetch_bonds.py` сам
определяет ошибку `CERTIFICATE_VERIFY_FAILED` и повторяет запросы с
контекстом, загружающим `certs/*.crt` (папка ищется относительно скрипта:
`<репо>/certs`). То есть пайплайн работает даже там, где CA в системное
хранилище не установлены и `SSL_CERT_FILE` не задан: в логе появляется
строка «SSL: системное хранилище не содержит корень НУЦ Минцифры — применяю
сертификаты из certs/». Шаг установки CA в workflow остаётся как страховка
для остальных инструментов (curl и т. п.).
