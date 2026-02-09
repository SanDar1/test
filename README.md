## Wormhole Solana -> Base bridge script

Файл: `bridge_sol_to_base.py`.

### Что делает
- Блокирует SPL токен `S` в Solana Token Bridge.
- Ждет signed VAA от guardians.
- Редимит VAA в сети Base через `completeTransfer`.

### Важно
- Перед запуском проверьте адрес контракта Wormhole Token Bridge в Base (`WORMHOLE_BASE_TOKEN_BRIDGE`).
- Сначала прогоняйте на очень маленькой сумме.
- Храните ключи только в безопасной среде.

### Установка
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Запуск
```bash
python bridge_sol_to_base.py \
  --amount 1000000 \
  --solana-secret-base58 '<SOLANA_SECRET_BASE58>' \
  --base-private-key '<BASE_EVM_PRIVATE_KEY>' \
  --recipient-base '0xYourBaseWallet'
```

### Переменные окружения
- `SOLANA_RPC` (по умолчанию `https://api.mainnet-beta.solana.com`)
- `BASE_RPC` (по умолчанию `https://mainnet.base.org`)
- `WORMHOLE_API` (по умолчанию `https://api.wormholescan.io`)
- `WORMHOLE_BASE_TOKEN_BRIDGE` (обязательно проверить перед запуском)
