# Orca: происхождение заимствований

Источник: https://github.com/stablyai/orca

Версия: `v1.4.274`, коммит `48fcb4dfa59a0b145779a98f6d92c2890ef58262`.
Правообладатель: Copyright (c) 2026 Lovecast Inc.
Полный текст MIT находится в [LICENSE](LICENSE) и должен поставляться вместе
с адаптированными модулями. Отдельное согласие или уведомление автора эта лицензия
не требует. Права на другие зависимости проверяются при их фактическом переносе.

## Перенесено

`../../operator_attention.py` адаптирует
[`orchestration-fleet-attention.ts`](https://github.com/stablyai/orca/blob/48fcb4dfa59a0b145779a98f6d92c2890ef58262/src/shared/orchestration/fleet/orchestration-fleet-attention.ts).

Сохранены категории внимания, отличие устаревшего наблюдения от запроса действия,
отдельное уведомление о завершении корневой работы и правило: доказанный выход
процесса не превращается одновременно в сообщение об отсутствии сведений о нём.

Изменения при переносе: Python вместо TypeScript, имена полей в snake_case,
необязательное поле liveness для объектов задач, у которых нет собственного процесса.
Проверка неизвестного verdict явная. Внешних зависимостей нет.

`../../operator_view.py` написан для GigaCode SDD и использует этот модуль.
Он не переносит Orca RPC, Electron, React, управление процессами.
Состояние контроллера не выдаётся за доказательство жизнеспособности процесса.

## Проверено для следующих этапов, но не перенесено

- `src/shared/orchestration/fleet/orchestration-fleet-agent-status-evidence.ts`:
  привязка наблюдения к экземпляру процесса и раздельные часы наблюдения/доставки.
- `src/shared/orchestration/fleet/orchestration-fleet-worker-projection.ts`:
  раздельные проекции результата, жизнеспособности и внимания.
- `src/shared/orchestration/workers/orchestration-worker-stop-receipt.ts`:
  квитанция остановки с результатами дочерних помощников и неподтверждённым выходом.
- `src/packages/process-host/src/retryable-process-exit-proof.ts`:
  совместное ожидание одной проверки выхода; неуспешное доказательство допускает повтор.

Не следует просто копировать их состояния в наш контроллер: подтверждённые факты,
идентичность процесса и владение ресурсами должны приходить из наших проверок ОС.

## Интерфейс

`../../operator_ui/app.js` адаптирует компактные строки сессий, порядок состояний
и раскрываемые подробности из `CrewRowView.tsx`, `CrewRowDetails.tsx` и
`crew-party-status.ts` той же версии Orca. Изучен также `OrchestrationCrewPanel.tsx`.
Компоненты React зависят от RPC, навигации и UI-библиотеки Orca, поэтому взаимодействия
реализованы на DOM API без переноса этой цепочки зависимостей. CSS, HTTP API,
формы вопросов и интеграция mailbox написаны для GigaCode SDD.


## Постановка задач и очередь вводных

При разработке веб-постановки и журнала вводных изучен коммит Orca
`eabe54cfc3cf1eb688aa14afd93b44eddfae41b8`:

- `src/renderer/src/hooks/composer-state/composer-submit-orchestration.ts`;
- `src/shared/agent-session/requests/agent-session-queued-message-wire.ts`;
- `src/main/native-chat/agent-session-journal/queued-messages/journal-queue-failure-policy.ts`.

Адаптированы принципы сохранения черновика, отдельной подготовки задачи,
постоянного номера отправки и различения очереди, доставки и результата.
Реализация в `operator_task.py`, `operator_dialogue.py` и `operator_ui/`
написана для протокола нашего контроллера на Python и обычном DOM.
TypeScript-компоненты, Electron и зависимости Orca не переносились.
