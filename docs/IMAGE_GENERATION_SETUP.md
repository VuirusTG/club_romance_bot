# Image Generation Providers & Router Setup

## 1. Архитектура провайдеров генерации изображений

Генерация артов в проекте построена на базе интерфейса `ImageGenerationProvider` ([`bot/services/content_engine/image_providers.py`](file:///d:/Кодинг/ТГ-боты/bot/services/content_engine/image_providers.py)).

Каждый провайдер изолирован, поддерживает строгий контроль стоимости, таймаутов, повторных попыток и возвращает нормализованный `ImageGenerationResult`.

```
                  ┌───────────────────────────────┐
                  │    ImageGenerationRouter      │
                  └──────────────┬────────────────┘
                                 │
           ┌─────────────────────┼─────────────────────┐
           ▼                     ▼                     ▼
┌─────────────────────┐┌─────────────────────┐┌─────────────────────┐
│ GeminiImageProvider ││CloudflareFluxProvide││KandinskyImageProvide│
│ (Imagen 3 REST)     ││ (Workers AI FLUX)   ││ (FusionBrain 3.1)   │
└─────────────────────┘└─────────────────────┘└─────────────────────┘
```

---

## 2. Спецификация провайдеров

### 1. Google Gemini (Imagen 3)
- **Модель**: `imagen-3.0-generate-002` (официальная модель генерации изображений в Google AI Studio).
- **Endpoint**: `https://generativelanguage.googleapis.com/v1beta/models/{model}:predict`
- **Аутентификация**: заголовок `x-goog-api-key: {GEMINI_API_KEY}` или параметр запроса `?key=...`.
- **Формат запроса**:
  ```json
  {
    "instances": [
      { "prompt": "..." }
    ],
    "parameters": {
      "sampleCount": 1,
      "aspectRatio": "1:1",
      "outputMimeType": "image/jpeg"
    }
  }
  ```
- **Формат ответа**: `predictions[0].bytesBase64Encoded`.
- **Стоимость**: **$0.030 за изображение** (3 цента).
- **Ограничения**: лимит запросов в минуту зависит от квоты проекта; требует включённой оплаты в Google Cloud Console.

### 2. Cloudflare Workers AI (FLUX Schnell)
- **Модель**: `@cf/black-forest-labs/flux-1-schnell`
- **Endpoint**: `https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/@cf/black-forest-labs/flux-1-schnell`
- **Аутентификация**: заголовок `Authorization: Bearer {CLOUDFLARE_API_TOKEN}`.
- **Формат запроса**:
  ```json
  {
    "prompt": "..."
  }
  ```
  *(Важно: передача параметра `num_steps` возвращает ошибку 400 Bad Input на текущей версии Workers AI)*.
- **Формат ответа**: прямой поток бинарных байт изображения JPEG.
- **Стоимость**: ~$0.003 - $0.005 за генерацию (включено в бесплатный лимит Workers AI до определённого порога нейронов).
- **Ограничения**: высокая скорость (1.5 - 3.5 секунды на арт), отличное качество композиции.

### 3. Kandinsky / FusionBrain (Сбер)
- **Модель**: Kandinsky 3.1
- **Endpoint**: `https://api-key.fusionbrain.ai/key/api/v1/text2image/run`
- **Аутентификация**: заголовки `X-Key` и `X-Secret`.
- **Формат**: асинхронная задача с поллингом статуса (`/key/api/v1/text2image/status/{uuid}`).
- **Стоимость**: бесплатный базовый тариф / API квота.

---

## 3. Переменные окружения (.env)

Для переключения и настройки провайдера используются следующие ключи в `.env`:

```env
# Выбор провайдера: gemini | cloudflare | kandinsky
IMAGE_PROVIDER=cloudflare

# Модель (в зависимости от провайдера)
# Для Gemini: imagen-3.0-generate-002
# Для Cloudflare: @cf/black-forest-labs/flux-1-schnell
IMAGE_MODEL=@cf/black-forest-labs/flux-1-schnell

# Флаги включения и сухих прогонов
IMAGE_GENERATION_ENABLED=true
IMAGE_DRY_RUN=false

# Политики отказоустойчивости
IMAGE_MAX_RETRIES=2
IMAGE_REQUEST_TIMEOUT=120

# Защита бюджета: максимальная допустимая цена за 1 арт в USD
IMAGE_MAX_COST_PER_IMAGE_USD=0.06

# Ключи доступа
GEMINI_API_KEY=
CLOUDFLARE_API_TOKEN=cfut_...
CLOUDFLARE_ACCOUNT_ID=bf8de9...
KANDINSKY_API_KEY=
KANDINSKY_SECRET_KEY=
```

---

## 4. Каскадный Fallback и защита бюджета

Класс `ImageGenerationRouter`:
1. **Проверка бюджета**: сравнивает расчетную стоимость генератора (`estimated_cost_usd`) с лимитом `IMAGE_MAX_COST_PER_IMAGE_USD`. Если модель превышает лимит, она отсекается.
2. **Проверка готовности**: проверяет наличие необходимых API ключей/токенов у провайдера.
3. **Автоматический Fallback**: если основной настроенный провайдер падает по тайм-ауту или квоте, роутер автоматически передаёт запрос следующему доступному провайдеру в списке (`fallback_order`).
4. **Аудит в БД**: все попытки генерации (успешные и неудачные), затраты, время выполнения, провайдер и путь к файлу фиксируются в таблице `image_generation_logs`.

---

## 5. Проверка работы и регенерация

### В панели администратора:
- При генерации черновика администратор видит изображение в превью.
- Кнопка **«🎨 Перегенерировать Арт»** (`admin:content:regen_art:<draft_id>`) позволяет запросить новый визуальный концепт и арт без изменения текста поста.

### Через командную строку (Smoke Test):
```bash
rtk python -c "
import asyncio
from bot.services.content_engine.image_providers import ImageGenerationRouter

async def test():
    router = ImageGenerationRouter()
    res = await router.generate_image('Romantic fantasy scene in ancient Egypt, Amen and Eva under moonlight')
    print('Success:', res.success, 'Provider:', res.provider, 'Cost:', res.cost_usd, 'File:', res.image_path)

asyncio.run(test())
"
```
