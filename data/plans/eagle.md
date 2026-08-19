# Eagle Specification and Implementation Plan

## Status

- Product: Eagle Chrome extension and Master companion service
- Target architecture: `MasterApp` in `src/master/app.py`, SQLite, and `EventBus`
- Worktree: `projects/master/eagle`
- Transport: authenticated HTTP bound to `127.0.0.1`
- Protocol version: `1`
- Current schema version: `3` (Eagle migration target: `4`)

## 1. Summary

Eagle is a local developer tool for attaching precise visual feedback to a web page and
sending it into Master. A developer explicitly activates Eagle on a browser tab, points at
an element, optionally draws annotations, dictates or types feedback, and sends one durable
capture bundle to Master.

Each capture contains:

- the user's feedback text;
- the current page URL and title;
- a descriptor for the selected element;
- the selected element rectangle and pointer position;
- optional vector annotations;
- one composited visible-tab PNG containing the selected-element outline, annotations, and
  a synthetic pointer marker.

Master resolves the page URL to a registered project. The user may select an eligible task.
If no task is selected, Eagle creates a new task directly in that project. If a task is
selected, Eagle attaches feedback directly to that task. Both paths bypass the Master router
because the project and intent are explicit.

Eagle integrates with the active `MasterApp` in `src/master/app.py`. It must not integrate
with the legacy `MasterApplication` in `src/master/core/loop.py`, Markdown backlogs, legacy
durable inbox, or the placeholder Unix-socket `LiveServer` command handlers.

## 2. Goals

### 2.1 Product goals

1. Reduce the time between seeing a UI problem and creating actionable work in Master.
2. Preserve the visual context that is normally lost in text-only feedback.
3. Make project and task targeting deterministic.
4. Support rapid consecutive feedback without disrupting normal browsing outside an
   explicit inspect session.
5. Keep submission durable and idempotent across extension retries and Master restarts.
6. Expose enough status for the extension to show whether feedback was accepted, applied,
   and completed.

### 2.2 Engineering goals

1. Build on SQLite and typed events rather than legacy state.
2. Keep Eagle domain logic independent of HTTP and Chrome-specific concerns.
3. Isolate most implementation in new `src/master/eagle/` and `eagle/` directories.
4. Make HTTP concurrency safe before accepting parallel extension requests.
5. Keep page mapping authoritative in Master, not only in browser storage.
6. Avoid storing unannotated duplicate screenshots.

## 3. Non-goals

The first release will not provide:

- full-page screenshot stitching;
- video or screen recording;
- multi-element selections;
- text-range annotations;
- persistent annotation overlays when revisiting a page;
- cloud synchronization or team collaboration;
- inspection inside iframes;
- reliable inspection of closed shadow roots;
- automatic repository detection from page JavaScript;
- creation of new Master projects from the extension;
- multimodal model prompt parts;
- automatic submission after speech recognition;
- Firefox or Safari support;
- Chrome Web Store publishing automation.

## 4. Architectural Context

### 4.1 Components used by Eagle

| Concern | Component | Eagle use |
|---|---|---|
| Application lifecycle | `src/master/app.py` | Start and stop the Eagle adapter after core services are ready |
| Persistence | `src/master/db/store.py` | Store mappings, task inputs, and submissions |
| Schema | `src/master/db/schema.py` | Run ordered migration to the Eagle schema version |
| Events | `src/master/events/bus.py` | Persist and publish Eagle and feedback events |
| Event taxonomy | `src/master/events/types.py` | Add capture and task-feedback event types |
| Tasks | `tasks` SQLite table | Create new tasks and project task status |
| Planning | `src/master/roles/planner.py` | Apply pending Eagle task inputs at safe checkpoints |
| Configuration | `src/master/config.py` | Enable and configure the adapter |

### 4.2 Gaps Eagle must address

The current `MasterApp` code has the following relevant gaps:

- the schema uses `CREATE TABLE IF NOT EXISTS` plus swallowed `ALTER TABLE` attempts
  instead of an ordered migration runner (current version: 3);
- `Store._in_transaction` is a bare `bool`, unsafe under concurrent coroutines;
- `Store.db` exposes the raw `aiosqlite` connection; `schema.py` and `EventBus` bypass
  `Store` methods and call `store.db.execute()`/`store.db.commit()` directly;
- `EventBus.emit()` commits on the raw connection before invoking subscribers sequentially
  with no timeout or error isolation;
- `EventBus.emit()` enriches events with task-title lookups before insert; any `record()`
  refactor must preserve this;
- task creation is embedded in `MasterApp._handle_input()` with inline `INSERT INTO tasks`
  and `asyncio.create_task(planner.run(task))`;
- `_resume_recovered_tasks` is a partial supervisor (startup scan of queued tasks that
  spawns planners) but lacks atomic claims, duplicate prevention, and stale-claim handling;
- `_deliver_feedback` sends fire-and-forget messages to active planner sessions for
  router-classified feedback; Eagle's durable checkpoint feedback is a separate mechanism;
- tasks have no durable input or feedback records;
- Planner only receives `Task.summary`;
- Planner has no checkpoint for feedback received while a task is active;
- Planner defines its own `ProjectConfig` dataclass (line 28) separate from
  `config.ProjectConfig`, lacking `base_branch`;
- Planner references undefined `logger` variable (line 204) — pre-existing bug;
- `LiveServer` has placeholder `send` and `status` responses;
- `aiohttp` and `aiosqlite` are dev-only dependencies but imported at runtime.

These are prerequisites or integration points, not reasons to use the legacy architecture.

## 5. System Topology

```text
Chrome tab
  |
  | content script: inspect, select, annotate
  v
Eagle side panel
  |
  | captureVisibleTab, composite, multipart upload
  v
Eagle service worker
  |
  | activation, injection, tab/document identity
  +---------------------------------------------+
                                                |
                                                v
                                 127.0.0.1 Eagle HTTP adapter
                                                |
                                                v
                                      EagleIngressService
                                      /       |        \
                                     v        v         v
                              artifact store SQLite   EventBus
                                                |
                                      task_inputs/tasks
                                                |
                                                v
                                             Planner
                                                |
                                                v
                                             Workers
```

The HTTP adapter is only a transport boundary. It delegates all validation, mapping,
idempotency, persistence, task creation, and feedback handling to `EagleIngressService`.

## 6. User Experience

### 6.1 Initial setup

1. The developer loads the unpacked Eagle extension.
2. Master runs with `[eagle].enabled = true`.
3. Master creates, if missing:
   - `data/eagle/adapter-token` with a random 32-byte token and mode `0600`;
   - `data/eagle/instance-id` with a stable UUID.
4. Eagle's setup screen asks for:
   - adapter URL, default `http://127.0.0.1:8765`;
   - the adapter token.
5. Eagle performs a handshake and pins the returned Master instance ID.
6. Credentials are stored in `chrome.storage.local`, restricted to trusted extension
   contexts.

There is no unauthenticated pairing endpoint in v1. The token is never placed in a URL,
query string, page DOM, content-script message, log, or synchronized browser storage.

### 6.2 Activation and page registration

1. The user clicks the Eagle toolbar action or uses its keyboard shortcut.
2. The service worker obtains temporary `activeTab` access.
3. The service worker opens the side panel directly from that user gesture. It must not wait
   for a network request because `chrome.sidePanel.open()` requires live user activation.
4. Before injecting inspection code, Eagle sends the current URL to the handshake endpoint.
5. Master normalizes and resolves the URL against authoritative page mappings.
6. If exactly one mapping matches, Eagle injects the content script and starts inspect mode.
7. If no mapping matches, the side panel shows configured Master projects and blocks
   inspection until the user registers a mapping.
8. If a mapping points to a project no longer configured in Master, Eagle shows a stale
   mapping error and offers correction or removal.

Registration creates a mapping only to an existing `MasterConfig.projects` entry. It does
not create or alter a project checkout.

### 6.3 Page mapping behavior

A mapping consists of:

- normalized origin: scheme, canonical host, and non-default port;
- normalized path prefix;
- configured Master project name.

Rules:

1. Only `http` and `https` URLs are accepted.
2. Query strings and fragments do not participate in matching.
3. Empty paths normalize to `/`.
4. Prefixes begin with `/` and omit a trailing slash except for `/`.
5. Matching respects segment boundaries: `/app` matches `/app` and `/app/settings`, but not
   `/application`.
6. The longest matching path prefix wins.
7. `(origin, path_prefix)` is unique.
8. Different schemes or ports are different origins.
9. A stale project mapping is reported and never silently redirected.
10. URL credentials and backslashes are rejected.
11. Hosts are lowercased, IDNA-normalized, stripped of a trailing dot, and IPv6-normalized.
12. Default ports are removed; non-default ports are retained.
13. Invalid percent triplets and encoded separators `%2F` and `%5C`, case-insensitively, are
    rejected.
14. Path percent bytes are decoded as strict UTF-8, normalized to Unicode NFC, and split into
    segments.
15. Encoded unreserved characters, including `%2E`, normalize to their literal form before
    literal `.` and `..` segments are removed.
16. Each remaining segment is re-encoded with RFC 3986 unreserved characters left literal
    and all percent hex uppercase. Repeated literal slashes are preserved.
17. Python and TypeScript run the same canonical input/output vector fixtures.

The registration form pre-fills the current URL directory as the path prefix and offers `/`
as a one-click alternative.

### 6.4 Inspect session

Inspection is always explicit. Eagle does not inject persistent content scripts and does not
intercept page input before activation.

During inspect mode:

1. Pointer movement highlights the topmost inspectable element.
2. Clicking locks the element without activating it.
3. Eagle opens the composer for text or voice feedback.
4. The user may add a rectangle, arrow, or freehand annotation.
5. `Escape` cancels the active stroke, then unlocks the element, then exits inspect mode on
   subsequent presses.
6. `Cmd+Enter` or `Ctrl+Enter` submits. A visible Send button provides the same action.
7. A successful durable acceptance clears the selection, annotations, and draft, then
   returns to hover inspection for rapid consecutive feedback.
8. A failed submission preserves the full draft and scene for retry.
9. The Done control exits inspect mode and restores normal page interaction.

### 6.5 Element selection

The selected element descriptor contains:

- tag name;
- role;
- accessible name;
- bounded visible text;
- stable selector chain;
- viewport-relative bounding rectangle;
- viewport-relative pointer position.

Each selector-chain item is a CSS selector within one document or open shadow root. A normal
DOM element has a one-item chain. An open-shadow descendant has selectors for each shadow
host followed by the target selector.

Selector preference within each root:

1. unique stable `id`;
2. unique `data-testid`, `data-test`, or `data-cy`;
3. tag plus stable classes;
4. `nth-of-type` path to a uniquely identifiable ancestor.

Eagle must not capture form values, passwords, cookies, arbitrary attributes, or full
`outerHTML`. Open shadow roots may be traversed through the selector chain. For a closed
shadow root, the host element is the maximum available target.

The MVP accessible name algorithm checks, in order: referenced `aria-labelledby` text,
`aria-label`, associated `label`, wrapping `label`, `alt`, `title`, then bounded visible text.
Role uses explicit `role` first, then a documented implicit-role map for common HTML controls.

The target rectangle preserves the raw viewport-relative `DOMRect`. It may have negative
coordinates or extend beyond the viewport, but it must have positive dimensions and
intersect the viewport. The pointer must be inside the viewport. Compositing clips the target
fill and border to screenshot bounds.

### 6.6 Annotation tools

The MVP supports:

- selected-element outline, always included;
- rectangle;
- arrow;
- freehand;
- undo;
- clear annotations.

The scene uses one high-contrast color and one fixed base stroke width. This is a feedback
tool, not a general drawing editor.

Limits:

- 500 annotation records;
- 5,000 total freehand points;
- freehand points closer than one CSS pixel are coalesced;
- one synthetic pointer marker per capture.

### 6.7 Voice feedback

Speech recognition runs in the side panel using `SpeechRecognition` or
`webkitSpeechRecognition`.

- interim text is visible but not submitted;
- final text is appended to the editable composer;
- sending is always explicit;
- permission denial, runtime failure, or API absence leaves text entry fully usable;
- the UI discloses that Chrome may use a remote recognition service.

### 6.8 Task selection

After page resolution, Eagle loads non-terminal tasks for the mapped project. Eligible task
states are:

- `queued`;
- `planning`;
- `running`;
- `reviewing`;
- `waiting` (Planner is awaiting user input via inbox; feedback is still valuable).

The selector always includes `New task`.

- `New task`: create a task directly in the mapped project.
- Existing task: create a durable feedback task input for that exact task.

The server revalidates project ownership and task state at submission time. A cross-project,
`integrating`, or terminal task is rejected. A `failed` task is rejected with a clear error;
the user should choose `New task` instead. Planner closes feedback admission atomically
before transitioning from `reviewing` to `integrating`.

## 7. Extension Architecture

### 7.1 Source tree

```text
eagle/
  package.json
  package-lock.json
  tsconfig.json
  eslint.config.js
  playwright.config.ts
  scripts/
    build.mjs
  src/
    manifest.json
    background/
      service-worker.ts
      tab-registry.ts
      message-router.ts
    content/
      index.ts
      inspector.ts
      overlay.ts
      annotations.ts
      selector.ts
    sidepanel/
      index.html
      index.css
      main.ts
      controller.ts
      speech.ts
      compositor.ts
      master-client.ts
    shared/
      protocol.ts
      schemas.ts
      geometry.ts
      scene.ts
      errors.ts
    assets/
      icon-16.png
      icon-32.png
      icon-48.png
      icon-128.png
  tests/
    unit/
    e2e/
      fixtures/
```

Build output goes to `eagle/dist/` and remains untracked.

### 7.2 Manifest

Eagle targets Manifest V3 and Chrome 116 or newer.

Required permissions:

- `activeTab`;
- `scripting`;
- `sidePanel`;
- `storage`.

Required host permission:

- `http://127.0.0.1/*`.

Eagle must not request `<all_urls>`, `tabs`, `desktopCapture`, `tabCapture`, or persistent
content-script access.

The manifest includes a stable public `key` so unpacked builds have a stable extension ID.
Master's default Eagle configuration allows that ID. Additional IDs may be configured.

### 7.3 Context ownership

| State | Owner | Lifetime |
|---|---|---|
| Hovered and locked element | Content script | Current document |
| Annotation scene and undo history | Content script | Current document |
| Active tab and document identity | Service worker and `storage.session` | Browser session |
| Capture queue, rate clock, activation generation | Service worker | Browser session |
| Feedback draft and speech session | Side panel | Panel session |
| Adapter URL, token, instance ID | `chrome.storage.local` | Persistent |
| Last project mapping and task list | Side panel cache | Until handshake refresh |
| Composited PNG | Side panel memory | Until durable acceptance |
| Submission receipt history | `chrome.storage.local` | Last 20 submissions |

The token is restricted with `chrome.storage.local.setAccessLevel({accessLevel:
"TRUSTED_CONTEXTS"})` so content scripts cannot read it.

### 7.4 Message protocol

All extension-context messages use a versioned envelope:

```ts
interface Envelope<T> {
  version: 1;
  id: string;
  type: string;
  payload: T;
}

interface Reply<T> {
  version: 1;
  replyTo: string;
  ok: boolean;
  result?: T;
  error?: { code: string; message: string };
}
```

Content-script messages are untrusted. The service worker derives `tabId`, `frameId`, and
`documentId` from `MessageSender`; it never trusts those identifiers from message payloads.

Primary commands:

| Command | Direction | Purpose |
|---|---|---|
| `ACTIVATE_TAB` | Panel to worker | Verify and inject into the active document |
| `SET_INSPECT_MODE` | Panel to content | Enter or exit hover inspection |
| `SET_TOOL` | Panel to content | Select pointer, rectangle, arrow, or freehand |
| `UNDO` | Panel to content | Undo the last completed annotation |
| `CLEAR_SCENE` | Panel to content | Clear selection and annotations |
| `ACQUIRE_CAPTURE_LEASE` | Panel to worker | Queue and reserve the extension-wide capture slot |
| `PREPARE_CAPTURE` | Panel to content | Freeze and validate the export scene |
| `CAPTURE_VISIBLE_TAB` | Panel to worker | Serialize, verify, capture, and re-verify active tab |
| `CAPTURE_FINISHED` | Panel to content | Restore overlay after capture attempt |
| `RELEASE_CAPTURE_LEASE` | Panel to worker | Release or abandon the capture slot |
| `CONTENT_STATE_CHANGED` | Content to panel | Report selection, tool, and stale state |
| `TAB_CONTEXT_CHANGED` | Worker to panel | Report tab navigation or activation change |

The panel uses a reconnecting `runtime.Port`. State is rehydrated after service-worker
suspension.

### 7.5 Extension state machine

```text
disconnected
  -> connecting
  -> unauthorized | incompatible | wrong_instance
  -> unregistered
  -> ready
  -> inspecting
  -> element_locked
  -> annotating
  -> preparing_capture
  -> uploading
  -> accepted
  -> inspecting

Any active state may transition to failed or cancelled.
```

Navigation invalidates the document-scoped scene. The panel must not reuse a selection after
the document ID or normalized URL changes.

## 8. Screenshot and Coordinate Contract

### 8.1 Scene coordinates

All scene geometry is stored in CSS viewport pixels:

```ts
interface CaptureFrame {
  cssWidth: number;
  cssHeight: number;
  scrollX: number;
  scrollY: number;
  devicePixelRatio: number;
  browserZoom: number;
  url: string;
  capturedAt: string;
}
```

The service worker also maintains a monotonic activation generation for each window. It
increments when the active tab changes, the inspected document navigates, or window focus
changes. The export context contains `tabId`, `windowId`, `documentId`, normalized URL, zoom,
and activation generation. These identifiers remain extension-internal and are not trusted
from the page.

The first lock or annotation establishes the frame. A change to scroll position, viewport
dimensions, device pixel ratio, browser zoom, document ID, or URL marks the scene stale.
The user must clear or restore the frame before submitting.

Desktop browser zoom is supported. Pinch zoom with `visualViewport.scale !== 1` is rejected
in v1.

### 8.2 Capture sequence

1. Side panel asks the service worker for an extension-wide capture lease.
2. Service worker queues the request, reads the last-capture clock from
   `chrome.storage.session`, enforces at least 500 ms between captures, verifies active tab,
   window, document, URL, zoom, and activation generation, then returns a short-lived lease
   token. No overlay is hidden while waiting in this queue.
3. Side panel requests `PREPARE_CAPTURE` only after receiving the lease.
4. Content script verifies that the selection is connected and the frame is not stale.
5. Content script recomputes the selected element rectangle, hides all Eagle overlays, starts
   the five-second restoration watchdog, and waits for two animation frames.
6. Content script returns an immutable scene and frame with its document identity.
7. Side panel sends the lease and immutable capture context to the service worker.
8. Service worker re-verifies the lease and capture identity, persists the current time as
   the last capture attempt, then calls
   `chrome.tabs.captureVisibleTab(windowId, {format: "png"})`. The rate clock advances for
   every API invocation, including errors and captures later discarded. Because the API
   captures the active tab rather than a supplied tab ID, this call is never treated as proof
   of identity.
9. Service worker immediately re-verifies active tab, window, document, URL, zoom, and
   activation generation. Any change discards the PNG; otherwise it returns the data URL.
10. Side panel sends `CAPTURE_FINISHED` and releases the lease in a `finally` block.
11. Side panel decodes and composites the scene onto the screenshot.
12. Side panel uploads only the composited PNG.

Lease state, expiry, activation generations, and the last-capture clock live in
`chrome.storage.session`, so service-worker suspension cannot reset throttling or leave a
permanent lock. An expired lease is cleared; the content-script watchdog restores the page.

### 8.3 Coordinate conversion

The actual screenshot dimensions are authoritative:

```text
scale_x = image_width / css_viewport_width
scale_y = image_height / css_viewport_height
stroke_scale = sqrt(scale_x * scale_y)

pixel_x = css_x * scale_x
pixel_y = css_y * scale_y
```

The compositor does not multiply by device pixel ratio or browser zoom separately. Chrome
may already incorporate them in image dimensions.

The capture is rejected if screenshot and viewport aspect ratios differ materially, which
indicates a tab switch or viewport change.

### 8.4 Draw order

1. Clean visible-tab screenshot.
2. Selected-element translucent fill and border.
3. Freehand, rectangle, and arrow annotations.
4. Synthetic pointer marker.

The synthetic pointer is a high-contrast bullseye, not an imitation system cursor. Native
mouse cursors are not assumed to appear in tab screenshots.

### 8.5 Image limits

- accepted media type: PNG only;
- maximum PNG size: 12 MiB;
- maximum complete HTTP request: 16 MiB;
- maximum image width or height: 12,000 pixels;
- PNG signature and IHDR dimensions are validated server-side;
- only the final composited PNG is retained.

## 9. Master Handshake and Page Resolution

### 9.1 Two-stage handshake

The handshake establishes both Master identity and page registration.

Request:

```http
GET /eagle/v1/handshake?url=https%3A%2F%2Fexample.test%2Fapp%2Fsettings
Authorization: Bearer <token>
Origin: chrome-extension://<eagle-id>
```

Response:

```json
{
  "schema_version": 1,
  "api_version": 1,
  "master_version": "0.1.0",
  "instance_id": "9ce09aa6-6d12-48a8-a45c-ab9e644dd169",
  "capabilities": {
    "screenshots": true,
    "annotations": ["rectangle", "arrow", "freehand"],
    "speech_transcript": true,
    "task_feedback": true
  },
  "page": {
    "status": "matched",
    "mapping_id": "map-b3f13d44",
    "project": "podium",
    "origin": "https://example.test",
    "path_prefix": "/app"
  },
  "projects": [
    {"name": "podium", "aliases": ["podium-repo"]}
  ]
}
```

Page statuses:

- `matched`;
- `unregistered`;
- `mapping_project_missing`;
- `unsupported_url`.

The extension pins `instance_id`. Every mutating request includes
`X-Master-Instance-ID`. A different instance requires explicit re-pairing.

### 9.2 Page mapping endpoints

| Method | Endpoint | Behavior |
|---|---|---|
| `GET` | `/eagle/v1/page-mappings?url=<url>` | List mappings relevant to the URL origin |
| `POST` | `/eagle/v1/page-mappings` | Create one authoritative mapping |
| `PUT` | `/eagle/v1/page-mappings/{id}` | Replace a mapping with a new immutable version |
| `DELETE` | `/eagle/v1/page-mappings/{id}` | Soft-delete one mapping |

Create request:

```json
{
  "schema_version": 1,
  "url": "http://localhost:3000/admin/settings",
  "path_prefix": "/admin",
  "project": "master"
}
```

The server derives and stores the normalized origin from `url`.

Mapping correction never mutates historical meaning. `PUT` soft-deletes the old mapping and
creates a replacement row in one transaction. Existing submissions retain the old mapping
ID; matching considers only active rows.

### 9.3 Eligible tasks endpoint

```http
GET /eagle/v1/tasks?url=<current-url>
```

Master resolves the URL server-side and returns eligible tasks only for the mapped project:

```json
{
  "schema_version": 1,
  "mapping_id": "map-b3f13d44",
  "project": "podium",
  "tasks": [
    {
      "id": "fix-settings-layout-a1b2c3",
      "summary": "Fix settings layout",
      "status": "running",
      "updated_at": "2026-08-17T12:00:00Z"
    }
  ]
}
```

## 10. HTTP Adapter

### 10.1 Configuration

Add to `MasterConfig`:

```toml
[eagle]
enabled = false
port = 8765
allowed_extension_ids = ["<stable-eagle-extension-id>"]
max_request_bytes = 16777216
artifact_retention_days = 30
```

The bind host is hard-coded to `127.0.0.1`; it is not configurable. Runtime validation
rejects invalid ports, non-positive limits, and malformed extension IDs.

Derived paths:

- token: `<data_dir>/eagle/adapter-token`;
- instance ID: `<data_dir>/eagle/instance-id`;
- artifacts: `<data_dir>/eagle/submissions/`.

### 10.2 Security controls

1. Bind only to literal `127.0.0.1`.
2. Require bearer authentication on all non-health, non-preflight requests.
3. Compare tokens in constant time.
4. Require an allowed `chrome-extension://<id>` Origin.
5. Return exact-origin CORS headers and `Vary: Origin`; never return `*`.
6. Exempt `OPTIONS` preflight from bearer authentication, but validate exact Origin,
   requested method, and requested headers before returning strict CORS headers.
7. Reject non-loopback `Host` headers.
8. Require `X-Master-Instance-ID` on all mutation requests.
9. Return `Cache-Control: no-store`.
10. Enforce request limits before buffering complete bodies.
11. Never accept client filesystem paths.
12. Never expose repository paths, session ports, prompts, tokens, or worker output through
    Eagle endpoints.

### 10.3 Health endpoint

`GET /eagle/v1/health` is unauthenticated and returns only:

```json
{"status": "ok", "api_version": 1}
```

It does not expose the instance ID, project names, or configuration.

### 10.4 Capture endpoint

```http
POST /eagle/v1/captures
Content-Type: multipart/form-data
Authorization: Bearer <token>
X-Master-Instance-ID: <instance-id>
```

Parts:

- `metadata`: UTF-8 JSON, maximum 256 KiB;
- `screenshot`: PNG, maximum 12 MiB.

Metadata:

```json
{
  "schema_version": 1,
  "request_id": "0d4357ca-465f-43a3-8988-4a0f65e4c49b",
  "mapping_id": "map-b3f13d44",
  "url": "https://example.test/app/settings?tab=account",
  "page_title": "Settings",
  "captured_at": "2026-08-17T12:00:00Z",
  "feedback": {
    "source": "voice",
    "text": "Move this action into the header"
  },
  "task_id": null,
  "viewport": {
    "css_width": 1440,
    "css_height": 900,
    "device_pixel_ratio": 2,
    "browser_zoom": 1,
    "scroll_x": 0,
    "scroll_y": 400
  },
  "target": {
    "tag": "button",
    "role": "button",
    "accessible_name": "Save",
    "text": "Save",
    "selector_chain": ["main > form > button.primary"],
    "rect": {"x": 1100, "y": 780, "width": 120, "height": 40},
    "pointer": {"x": 1160, "y": 800}
  },
  "annotations": []
}
```

Validation limits:

- request ID: canonical UUID;
- feedback: 1 to 10,000 normalized characters;
- page title: maximum 500 characters;
- URL: maximum 8,192 characters;
- element text and accessible name: maximum 500 characters each;
- selector chain: maximum 8 items and 2,000 total characters;
- finite pointer geometry bounded by the viewport and a positive target rectangle that
  intersects the viewport, with offscreen target coordinates permitted;
- annotations and freehand points within scene limits.

The server re-resolves `url` and requires the result to equal `mapping_id`. It never trusts a
client-supplied project name.

Successful response:

```json
{
  "schema_version": 1,
  "submission_id": "0d4357ca-465f-43a3-8988-4a0f65e4c49b",
  "project": "podium",
  "route": "new_task",
  "route_status": "accepted",
  "input_status": "pending",
  "task": {
    "id": "move-this-action-a1b2c3",
    "status": "queued",
    "summary": "Move this action into the header"
  },
  "replayed": false
}
```

### 10.5 Submission status endpoint

```http
GET /eagle/v1/submissions/{submission_id}
```

Response includes:

- submission status: `accepted`, `applied`, or `failed`;
- task input status: `pending`, `delivering`, `applied`, or `failed`;
- task ID, summary, and current task status;
- route: `new_task` or `task_feedback`;
- error code and retryability when failed;
- whether the screenshot artifact is retained or expired.

The extension polls after 500 ms, 1 second, then every 2 seconds while open. It stops
polling when input is applied and task status is terminal, or when submission status fails.

### 10.6 Error contract

All errors use:

```json
{
  "error": {
    "code": "page_unregistered",
    "message": "This page is not bound to a Master project.",
    "retryable": false,
    "details": {}
  }
}
```

| HTTP status | Cases |
|---|---|
| `400` | Malformed URL, JSON, geometry, annotation, or request ID |
| `401` | Missing or incorrect token |
| `403` | Disallowed extension origin or Host |
| `404` | Unknown mapping, task, or submission |
| `409` | Wrong instance, unregistered page, stale mapping, terminal task, or idempotency conflict |
| `413` | Metadata, screenshot, or complete request too large |
| `415` | Non-PNG screenshot or invalid multipart content type |
| `422` | Empty feedback, cross-project task, or invalid task relationship |
| `503` | Adapter starting, stopping, or database unavailable |

The adapter must not turn a post-commit event subscriber failure into an HTTP failure.

## 11. Persistence Model

### 11.1 Schema migration

Eagle requires an ordered migration framework to replace the current pattern of unconditional
`CREATE TABLE IF NOT EXISTS` plus swallowed `ALTER TABLE` attempts. The current schema is at
version 3 (tables: `events`, `tasks`, `workers`, `sessions`, `inbox`, `brainstorm_sessions`,
`brainstorm_rounds`, `review_cards`, `experiences`, `learnings`). Eagle's migration target is
version 4.

Requirements:

1. A fresh database creates the latest schema (version 4).
2. An existing version 3 database migrates transactionally to version 4.
3. Initialization is idempotent.
4. Databases newer than the executable are rejected.
5. The version row is updated only after a migration succeeds.
6. Migration tests use a real version 3 fixture.
7. The existing swallowed-error `ALTER TABLE` migrations (versions 2 and 3) are preserved
   as ordered entries so the runner handles all historical versions.

The migration also adds nullable `planner_claim_id` and `planner_claimed_at` columns to
`tasks`. They support atomic queued-task claims without overloading `planner_session`, which
is populated only after a Planner session is acquired.

### 11.2 `page_mappings`

```sql
CREATE TABLE page_mappings (
    id TEXT PRIMARY KEY,
    origin TEXT NOT NULL,
    path_prefix TEXT NOT NULL,
    project TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE INDEX idx_page_mappings_origin
    ON page_mappings(origin);

CREATE UNIQUE INDEX idx_page_mappings_active_origin_prefix
    ON page_mappings(origin, path_prefix)
    WHERE deleted_at IS NULL;
```

Project is intentionally not a foreign key because configured projects are not stored in a
SQLite projects table. Every read and mutation validates it against current configuration.
Mappings are immutable historical versions: removal sets `deleted_at`, and matching excludes
deleted rows.

### 11.3 `task_inputs`

`task_inputs` is a generic task-input seam. Eagle is its first external source.

```sql
CREATE TABLE task_inputs (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('initial', 'feedback')),
    source TEXT NOT NULL,
    text TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL CHECK(status IN ('pending', 'delivering', 'applied', 'failed')),
    delivery_id TEXT NOT NULL UNIQUE,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT,
    application TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_task_inputs_pending
    ON task_inputs(task_id, status, created_at);
```

`data` stores bounded JSON containing the page, target, annotations, and artifact reference.
It never stores PNG bytes. `delivery_id` is included in every planner message. `application`
stores the structured planner decision that consumed the input.

### 11.4 `eagle_submissions`

```sql
CREATE TABLE eagle_submissions (
    id TEXT PRIMARY KEY,
    payload_sha256 TEXT NOT NULL,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    task_input_id TEXT NOT NULL UNIQUE REFERENCES task_inputs(id) ON DELETE CASCADE,
    route TEXT NOT NULL CHECK(route IN ('new_task', 'task_feedback')),
    mapping_id TEXT NOT NULL REFERENCES page_mappings(id),
    source_url TEXT NOT NULL,
    page_title TEXT NOT NULL,
    artifact_dir TEXT NOT NULL,
    screenshot_sha256 TEXT NOT NULL,
    screenshot_bytes INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('accepted', 'applied', 'failed')),
    artifact_expires_at TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_eagle_submissions_task
    ON eagle_submissions(task_id, created_at);
```

All paths are relative to `<data_dir>/eagle`. Clients never submit filesystem paths.

### 11.5 `task_actions` and `task_input_action_links`

Structured Planner decisions that cause durable work use an action ledger:

```sql
CREATE TABLE task_actions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    action_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('plan_revision', 'review_invalidation', 'rework')),
    payload TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending', 'running', 'completed', 'failed', 'superseded')),
    claim_token TEXT,
    claimed_at TEXT,
    worker_id TEXT REFERENCES workers(id) ON DELETE SET NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(task_id, action_key)
);

CREATE INDEX idx_task_actions_pending
    ON task_actions(task_id, status, created_at);

CREATE TABLE task_input_action_links (
    task_input_id TEXT NOT NULL REFERENCES task_inputs(id) ON DELETE CASCADE,
    task_action_id TEXT NOT NULL REFERENCES task_actions(id) ON DELETE CASCADE,
    PRIMARY KEY(task_input_id, task_action_id)
);
```

Checkpoint application stores the model's structured decision and inserts deterministic
task-level actions plus links to every consumed input in the same transaction that marks the
inputs applied. A consolidated decision may link one action to several inputs. `action_key`
is a deterministic hash of task ID, action kind, normalized payload, and the sorted consumed
input IDs.

Action execution transactionally claims a row, creates a deterministic `workers` row derived
from the action ID, and stores that worker ID on the action before any worker process starts.
After commit it starts or resumes that worker. Recovery resets stale running claims to
pending only after proving that worker and its session do not survive, then reuses the same
worker ID. A completed action is never spawned again.

### 11.6 Artifact layout

```text
data/eagle/
  adapter-token
  instance-id
  submissions/
    <submission-id>/
      capture.png
      capture.json
  staging/
    .<submission-id>-<nonce>/
```

`capture.json` contains canonical validated metadata plus checksums. It contains no token.

Write sequence:

1. Stream upload into a private staging directory.
2. Validate PNG signature, dimensions, size, and metadata.
3. Compute screenshot and canonical payload hashes.
4. Resolve mapping and task target provisionally for early validation.
5. Check idempotency.
6. Atomically rename staging to the final submission directory.
7. In one database transaction, re-resolve the active mapping, reload task project and
   status, and create the task if needed, task input, submission, and durable events. A
   concurrent transition to `integrating` or terminal state therefore rejects feedback.
8. Commit.
9. Publish committed events to in-process subscribers.
10. Return `202 Accepted`.

A crash after step 6 but before step 8 leaves an orphan directory. Startup reconciliation
removes staging directories and final directories with no submission row after a grace
period.

### 11.7 Idempotency

The client-generated submission UUID is the idempotency key.

`payload_sha256` is computed over canonical UTF-8 JSON for all validated metadata, including
the request ID and capture timestamp, followed by a zero byte and the lowercase screenshot
SHA-256 text. JSON uses sorted keys, no insignificant whitespace, and normalized strings.

- Same ID and same canonical payload hash: return the original result with
  `replayed: true`.
- Same ID and different hash: return `409 idempotency_conflict`.
- The original accepted task and task input are never duplicated.
- Extension retries always reuse the same request ID until the user changes the scene or
  feedback. Any change creates a new request ID.

After upload validation and hash calculation, replay lookup occurs before current mapping or
task-state validation. An already accepted identical request still returns its original
receipt after a mapping changes or its task becomes terminal. New request IDs always require
current mapping and task validation.

### 11.8 Retention

Submission metadata and idempotency remain durable for as long as the task remains in
history. Screenshot artifacts are retained until 30 days after the task reaches a terminal
state, configurable through `artifact_retention_days`. The terminal-state handler sets
`artifact_expires_at` once; hygiene uses that durable timestamp rather than task
`updated_at`.

After artifact cleanup:

- the submission and task input remain;
- status reports `artifact_status: expired`;
- checksum, dimensions, and byte count remain;
- cleanup never removes artifacts for non-terminal tasks.

When `HygieneService` prunes a completed task, it first removes all referenced Eagle artifact
directories. It deletes the task only after filesystem cleanup succeeds; foreign-key
cascades then remove task inputs and submissions. This intentionally ends idempotency after
the complete task-history retention window, not merely after screenshot expiry.

## 12. Transaction and Event Requirements

### 12.1 Store concurrency

Before the HTTP adapter is enabled, `Store` must prevent unrelated coroutines from joining
another coroutine's transaction.

Required behavior:

- one `asyncio.Lock` serializes operations on the single connection;
- the transaction owner is tracked by current asyncio task or a `ContextVar`;
- owner operations execute without reacquiring the lock;
- non-owner operations wait until commit or rollback;
- nested transactions are either explicitly rejected or implemented with savepoints;
- cancellation always rolls back and releases ownership.
- the raw connection is private; schema and EventBus code use owner-aware Store methods;
- no code outside `Store` executes `commit`, `rollback`, or SQL directly on the connection.

### 12.2 Event persistence and publication

`EventBus` must distinguish persistence from subscriber publication:

- `record(...)` inserts an event and returns its durable record without committing an
  enclosing transaction;
- `publish(record)` invokes a snapshot of subscribers after commit;
- `emit(...)` remains the convenience method for standalone record plus publish;
- subscriber calls run in isolated tasks with bounded timeouts;
- subscriber failures or hangs are logged independently and do not undo committed state or
  delay Eagle's HTTP acceptance response;
- Eagle records its state changes and events in the same transaction, then publishes after
  commit.

Durable consumers such as task scheduling and Planner feedback always scan SQLite on startup
and at checkpoints. Events are wake-ups, not the sole delivery mechanism.

### 12.3 New events

| Event | Required data |
|---|---|
| `eagle_capture_accepted` | submission ID, route, task input ID |
| `task_feedback_received` | submission ID, task input ID |
| `task_feedback_applied` | submission ID, task input ID |
| Existing `task_created` | source `eagle`, task input ID |
| Existing `task_queued` | source `eagle` |

Event payloads exclude feedback text, full URLs, selectors, and filesystem paths. Consumers
load sensitive details from authorized domain services when needed.

## 13. Eagle Domain Service

### 13.1 Source tree

```text
src/master/eagle/
  __init__.py
  config.py
  errors.py
  models.py
  schema.py
  mappings.py
  storage.py
  service.py
  http.py
  reconciliation.py
```

### 13.2 Responsibilities

`EagleIngressService` owns:

- URL normalization and page resolution;
- mapping CRUD with project validation;
- eligible-task queries;
- metadata and task-target validation;
- artifact staging and finalization;
- canonical payload hashing;
- idempotent submission handling;
- deterministic new-task creation;
- durable task-feedback creation;
- submission status projection;
- startup artifact reconciliation.

It does not own:

- HTTP parsing or CORS;
- Chrome messaging;
- screenshot compositing;
- LLM routing;
- Planner lifecycle;
- repository worktrees.

### 13.3 New task semantics

For `task_id = null`:

1. Resolve project from mapping.
2. Normalize feedback.
3. Generate summary from the first 120 characters at a word boundary.
4. Create a `feature` task in `queued` state.
5. Create an `initial` task input containing full feedback and evidence.
6. Create the accepted submission pointing to both.
7. Record `task_created`, `task_queued`, and `eagle_capture_accepted` in the transaction and
   publish them after commit.

The router is not called. Planner may refine implementation details during research.
The `TaskSupervisor`, not the HTTP request handler, claims and starts the queued task.

### 13.4 Existing task feedback semantics

For a selected task:

1. Resolve project from mapping.
2. Load the task.
3. Require task project to equal mapped project.
4. Require status `queued`, `planning`, `running`, `reviewing`, or `waiting`.
5. Reject `failed` or `cancelled` tasks with `task_terminal`; the user should choose
   `New task`. The existing `_deliver_feedback` retry path (which creates a new task from a
   failed one) is a separate router-initiated mechanism that Eagle does not use.
6. Create a `feedback` task input in `pending` state.
7. Create the accepted submission.
8. Emit `task_feedback_received` and `eagle_capture_accepted`.

Acceptance is immediate and durable. It does not abort an in-flight model request or worker
tool call. Planner applies feedback cooperatively at the next checkpoint.

Feedback admission and Planner's transition to `integrating` share the Store transaction
lock. Planner may enter `integrating` only after proving no `pending` or `delivering` task
input exists and no linked task action is `pending`, `running`, or `failed` in the same
transaction. A submission that wins the lock first is observed and applied; a submission
that runs after the transition is rejected.

A failed action invalidates review approval. A retry of unchanged work moves the same row
back to `pending` and increments attempts. A materially revised action marks the failed row
`superseded` and inserts a replacement in the same transaction. Integration ignores
`completed` and `superseded` actions but blocks on `pending`, `running`, or `failed`. After the
configured retry limit, the task fails or asks for user input; it never enters integration
with an unresolved feedback-derived action.

### 13.5 Queued-task supervision

Eagle-created tasks require the same durable scheduling path as every other task. `MasterApp`
already has a partial supervisor in `_resume_recovered_tasks` (startup scan of queued tasks
that spawns planners) and inline task creation in `_handle_input`. The `TaskSupervisor` must
subsume both, centralizing all queued-task claiming. It provides these guarantees:

1. Scan all `queued` tasks on startup.
2. Treat `task_queued` events only as wake-ups.
3. Generate a claim UUID and atomically set `status = 'planning'`, `planner_claim_id`, and
   `planner_claimed_at` with `UPDATE ... WHERE status = 'queued'` before creating a Planner.
4. Start Planner with the claim UUID. Planner verifies the row is already `planning` with the
   same claim and does not repeat the queued-to-planning transition.
5. Populate `planner_session` after session acquisition without changing the claim UUID.
6. Keep one in-process Planner task per claimed task ID.
7. Prevent duplicate planners when startup scan and event wake-up race.
8. Treat a claim as stale only when its age exceeds the configured threshold and neither an
   in-process Planner nor a live Planner session owns it.
9. On Planner process failure, persist failure or clear the claim and return the task to
   `queued` according to recovery policy.
10. On application restart, recovery clears interrupted claims while resetting tasks, then
    the supervisor scans queued tasks.

The supervisor belongs to core, not the Eagle HTTP adapter. It replaces the inline task
creation in `_handle_input` and the startup scan in `_resume_recovered_tasks`.

## 14. Planner Integration

### 14.1 Checkpoints

Planner checks for pending task inputs:

1. before the initial research prompt;
2. after user question answers and before finalizing the plan;
3. before spawning workers;
4. after self-execution;
5. after worker execution and before review;
6. immediately after each review response;
7. before rework;
8. immediately before atomically closing feedback admission and entering integration.

Feedback received during a long-running model call or worker run remains pending until the
next checkpoint. The extension shows `accepted` separately from `applied`.

### 14.2 Applying inputs

At a checkpoint, Planner:

1. loads all task inputs as historical context and claims pending inputs in creation order by
   moving them to `delivering` and incrementing attempts;
2. renders a bounded evidence summary containing each delivery ID, feedback, page URL,
   element descriptor, and absolute screenshot path;
3. sends one consolidated update to the planner session, except that the first research
   prompt itself is the single delivery call for initial inputs;
4. requires a structured response listing consumed input IDs and revised executable state;
5. during planning, replaces the local `plan` and `briefs` with the returned full revision;
6. after execution starts, installs the returned rework/review decision and invalidates an
   earlier approval when necessary;
7. stores the structured application, inserts deterministic `task_actions` and
   `task_input_action_links`, and moves consumed inputs to `applied` in one database
   transaction;
8. updates Eagle submissions to `applied` and records `task_feedback_applied` events;
9. publishes those committed events without delaying the checkpoint;
10. returns unconsumed or failed deliveries to `pending` with an error.

The current Planner behavior of sending an update while retaining the original local `plan`
is insufficient. Every material planning checkpoint must return a full revised plan that
replaces executable state. A post-execution checkpoint must return explicit rework briefs or
an explicit decision that existing work still satisfies the new input.

The initial research checkpoint claims initial inputs, includes them in the research prompt,
and applies them from that response. It does not send a separate pre-research update. On
restart, the first research prompt includes all historical task inputs, including previously
applied inputs, so Planner context can be reconstructed without relying on an old model
session.

### 14.3 Delivery guarantee

Model-session delivery is at least once, not exactly once. The OpenCode session protocol does
not provide an idempotency key. A crash after `SessionPool.send()` but before the database
application may cause the same delivery ID to be sent again.

Eagle guarantees:

- one durable task input per submission;
- idempotent orchestration state updates keyed by input ID;
- at-least-once Planner delivery using a stable delivery ID;
- no duplicate task or feedback row, and no duplicate completed rework action after a
  committed application and action-ledger entry;
- reconstructable context after restart.

It does not claim that a model will never observe the same delivery twice. Prompts instruct
the model to treat repeated delivery IDs as duplicates.

### 14.4 Worker access

Planner includes screenshot paths in worker briefs only when that worker needs the evidence.
The OpenCode tool policy must allow read-only access to `<data_dir>/eagle/submissions` in
addition to the task worktree.

V1 uses filesystem image paths because the current session client sends text prompt parts.
Direct image prompt parts are a future enhancement.

### 14.5 Restart and terminal behavior

Pending and delivering task inputs remain in SQLite. Startup reconciliation resets
`delivering` inputs to `pending`, preserving the delivery ID and attempt count. The task
supervisor restarts queued work; Planner reconstructs context from all task inputs and
retries pending delivery.

If a task fails or is cancelled while task inputs remain pending or delivering, the terminal
transition marks those inputs and their submissions `failed` with `task_terminal`. A task may
reach `done` only after feedback admission is closed and no input remains pending or
delivering.

## 15. Unsupported and Failure States

### 15.1 Unsupported pages

Eagle does not inspect:

- `chrome://` pages;
- `chrome-extension://` pages;
- Chrome Web Store pages;
- DevTools;
- the built-in PDF viewer;
- file URLs unless file access is explicitly supported in a future release.

The side panel shows a clear unsupported-page message and does not inject content code.

### 15.2 Iframes

V1 inspects only the top-level document. Hovering a cross-origin or same-origin iframe may
select the iframe element itself, not its interior content.

### 15.3 Adapter unavailable

- Connection refused: show disconnected and retain the local scene.
- Port occupied during Master startup: Master remains operational, emits an Eagle lifecycle
  error, and reports Eagle unavailable.
- Store unavailable: return `503` before accepting artifacts.
- Master stopping: reject new uploads; allow a committed request to return its receipt.

### 15.4 Navigation and tab changes

- Navigation invalidates selection and annotations.
- A tab switch during capture aborts before upload.
- URL changes after handshake are re-resolved server-side and may return
  `page_mapping_changed`.
- A document mismatch restores overlays through the watchdog and retains feedback text.

### 15.5 Filesystem failures

- Failure before final artifact rename: remove staging and return failure.
- Failure after rename but before DB commit: return failure; startup reconciliation removes
  the orphan.
- DB commit succeeds but response is lost: retry with the same ID returns the original
  receipt.
- Artifact retention deletion failure is logged and retried by hygiene without changing task
  state.

### 15.6 Shutdown ordering

Shutdown follows this order:

1. Stop Eagle HTTP admission and return `503` to new requests.
2. Drain request handlers that have entered durable submission processing.
3. Stop TaskSupervisor wake-ups and new claims.
4. Checkpoint, cancel, or await active Planners according to recovery policy; retain claim
   state until interruption is durably recorded.
5. Stop session processes and background event subscribers.
6. Close the SQLite Store.

A committed Eagle task is visible to the next startup scan even if shutdown begins before its
Planner is claimed. The Store never closes while a request, claim, or checkpoint transaction
is active.

## 16. Observability

Master logs and events include:

- adapter start and stop;
- bind failure;
- authentication failure count without tokens;
- mapping creation and removal;
- accepted submission ID, route, project, and task ID;
- idempotent replay;
- artifact reconciliation actions;
- task input application or failure.

Logs must not include:

- bearer tokens;
- screenshot bytes;
- full feedback text;
- full query strings;
- page form values;
- raw multipart bodies.

## 17. Test Strategy

### 17.1 Python unit and integration tests

New test modules:

```text
tests/test_eagle_models.py
tests/test_eagle_mappings.py
tests/test_eagle_storage.py
tests/test_eagle_service.py
tests/test_eagle_http.py
tests/test_eagle_reconciliation.py
tests/test_eagle_planner_inputs.py
tests/test_eagle_lifecycle.py
```

Existing modules extended only where shared infrastructure changes:

- `tests/test_db.py`;
- `tests/test_events.py`;
- `tests/test_config.py`;
- `tests/test_app_new.py`;
- `tests/test_planner.py`.

### 17.2 Extension unit tests

Use Vitest and jsdom for:

- URL normalization vectors shared with Python and API schema validation;
- message envelope validation;
- selector uniqueness and fallback;
- accessible-name extraction;
- rectangle normalization;
- arrowhead geometry;
- freehand coalescing and limits;
- CSS-to-image coordinate conversion;
- aspect-ratio mismatch detection;
- stale scene transitions;
- speech transcript accumulation;
- error and status mapping;
- idempotent retry behavior.

### 17.3 Browser end-to-end tests

Use Playwright with headed Chromium and the unpacked extension.

Required scenarios:

1. Nothing is injected before explicit activation.
2. Unsupported pages fail clearly.
3. Unregistered page opens registration and blocks inspection.
4. Mapping registration enables inspection.
5. Hover follows nested and transformed elements.
6. Lock click does not activate the page element.
7. Rectangle, arrow, freehand, element outline, and pointer appear in the PNG.
8. Coordinates remain aligned at device pixel ratios 1 and 2.
9. Coordinates remain aligned at Chrome zoom 80%, 125%, and 200%.
10. The side panel opens directly from the activation gesture before handshake.
11. Tab switch or activation-generation change during capture aborts and restores the
    overlay.
12. Navigation invalidates the scene.
13. Successful acceptance resets into hover mode.
14. Failed upload preserves draft and scene.
15. Reopening the panel resumes submission polling.
16. Speech denial and unsupported recognition preserve text input.
17. Concurrent capture attempts from two windows serialize across service-worker suspension.

Speech service behavior is mocked in automation. One manual microphone smoke test remains.

### 17.4 Acceptance matrix

| ID | Scenario | Required result |
|---|---|---|
| DB-1 | Fresh database | Latest schema and indexes created |
| DB-2 | Version 1 database | Migrates without task or event loss |
| DB-3 | Concurrent submissions | No transaction leakage or duplicate IDs |
| MAP-1 | Exact origin and prefix | Correct project returned |
| MAP-2 | Multiple matching prefixes | Longest prefix wins |
| MAP-3 | `/app` versus `/application` | Boundary mismatch rejected |
| MAP-4 | Query or fragment changes | Same mapping returned |
| MAP-5 | Different scheme or port | No mapping returned |
| MAP-6 | Removed project | Stale mapping error returned |
| MAP-7 | Correct or delete used mapping | Historical submission remains valid; old mapping inactive |
| MAP-8 | IDNA, IPv6, dot segments, escaping | Python and TypeScript normalize identically |
| AUTH-1 | Missing or wrong token | `401`, no side effects |
| AUTH-2 | Disallowed extension origin | `403`, no side effects |
| AUTH-3 | Wrong Master instance | `409 wrong_instance` |
| AUTH-4 | Valid CORS preflight without bearer token | Strict exact-origin response, no mutation |
| API-1 | Oversized or non-PNG image | `413` or `415`, no final artifact |
| API-2 | Identical request replay | Original receipt, `replayed=true` |
| API-3 | Changed request with same ID | `409 idempotency_conflict` |
| CAP-1 | Normal DPR screenshot | Pointer and annotations align |
| CAP-2 | Browser zoom | Pointer and annotations align |
| CAP-3 | Eagle overlay hidden | Hover UI absent from PNG |
| CAP-4 | Active tab or generation changes | Capture aborts safely |
| CAP-5 | URL changes after handshake | Server rejects stale mapping |
| CAP-6 | Rapid successful or failed capture attempts | Every invocation counts toward two calls per second |
| CAP-7 | Two windows and service-worker restart | Lease and rate clock survive; overlays restore |
| ROUTE-1 | New task | Task, initial input, submission, events are atomic |
| ROUTE-1A | New task accepted while supervisor sleeps | Startup/event scan claims one Planner |
| ROUTE-2 | Eligible selected task | Feedback attaches without router |
| ROUTE-3 | Cross-project task | `422 task_project_mismatch` |
| ROUTE-4 | Terminal task | `409 task_not_feedbackable` |
| ROUTE-5 | Feedback during execution | Accepted now, applied at checkpoint |
| ROUTE-6 | Crash after model send | Same delivery ID may resend; durable application remains idempotent |
| ROUTE-7 | Feedback races integration | It is applied before transition or rejected after transition |
| ROUTE-8 | Task fails or cancels with pending input | Input and submission become failed |
| ROUTE-9 | Feedback revises an existing plan | Returned structured plan replaces executable local state |
| ROUTE-10 | Crash between rework claim and process start | Same deterministic worker resumes; no orphan duplicate |
| ROUTE-11 | Failed action is revised | Old row is superseded; replacement must complete before integration |
| STATUS-1 | Task transitions | Extension reflects SQLite task status |
| STATUS-2 | Planner applies input | Submission transitions to applied |
| FS-1 | Malicious paths | Cannot escape `data/eagle` |
| FS-2 | DB or filesystem failure | No false accepted response |
| LIFE-1 | Shutdown during upload | Uncommitted upload rejected or reconciled |
| LIFE-2 | Port occupied | Master remains usable; Eagle unavailable |
| LIFE-3 | Completed task hygiene prune | Artifacts removed before cascading metadata deletion |
| LIFE-4 | Shutdown races accepted capture | Capture commits and is recovered, or receives `503`; no orphan task |

## 18. Implementation Plan

### Phase 0: Freeze contracts and fixtures

Scope:

- commit this specification;
- add shared JSON fixtures for handshake, capture, status, and errors;
- add shared URL normalization vectors, including IDNA, IPv6, dot segments, ports, and
  percent encoding;
- define protocol version constants in Python and TypeScript;
- document the stable extension ID strategy;
- reserve event names.

Files:

- `data/plans/eagle.md`;
- `tests/fixtures/eagle/*.json`;
- `eagle/tests/fixtures/*.json`.

Exit criteria:

- Python and TypeScript fixtures describe identical contracts;
- no unresolved product or routing decisions remain.

### Phase 1: Harden persistence infrastructure

Scope:

- replace swallowed-error `ALTER TABLE` pattern with ordered schema migrations;
- migrate version 3 to version 4 (Eagle tables and `planner_claim_id`/`planner_claimed_at`
  columns on `tasks`);
- preserve existing migrations (versions 2 and 3) as ordered runner entries;
- make Store transactions coroutine-safe with `asyncio.Lock` and task ownership;
- make `Store.db` private; route all SQL through owner-aware Store methods;
- update `schema.py` and `EventBus` to use Store methods instead of raw connection;
- separate `EventBus` into `record()` (insert without commit) and `publish()` (invoke
  subscribers after commit), preserving task-title enrichment in `record()`;
- run subscribers in isolated tasks with bounded timeouts;
- move `aiosqlite` to runtime dependencies;
- fix undefined `logger` in `planner.py` (line 204).

Primary files:

- `src/master/db/schema.py`;
- `src/master/db/store.py`;
- `src/master/events/bus.py`;
- `src/master/roles/planner.py` (logger fix only);
- `pyproject.toml`;
- `tests/test_db.py`;
- `tests/test_events.py`.

Exit criteria:

- fresh and version 3 databases initialize correctly to version 4;
- concurrent writer tests prove transaction isolation;
- no code outside Store calls `execute`, `commit`, or `rollback` on the raw connection;
- subscriber failure cannot alter committed operation results;
- subscriber timeout cannot block callers;
- full existing test suite (612 tests) passes.

### Phase 2: Implement Eagle domain and storage

Scope:

- add Eagle models and errors;
- add URL normalization and longest-prefix mappings;
- implement soft-deleted mapping versions and correction;
- add schema tables and queries;
- implement artifact staging, hashing, atomic rename, and reconciliation;
- implement eligible task listing;
- implement idempotent new-task and feedback submission;
- implement the task-level action ledger, input-action links, worker references, and claim
  recovery;
- update task pruning to remove Eagle artifacts before cascading task deletion, skipping the
  prune when filesystem cleanup fails;
- implement submission status projection.

Primary files:

- `src/master/eagle/models.py`;
- `src/master/eagle/errors.py`;
- `src/master/eagle/schema.py`;
- `src/master/eagle/mappings.py`;
- `src/master/eagle/storage.py`;
- `src/master/eagle/service.py`;
- `src/master/eagle/reconciliation.py`;
- `tests/test_eagle_*.py`.

Exit criteria:

- service tests pass without HTTP, TUI, or a browser;
- new-task creation and selected-task feedback are atomic;
- replay and conflict behavior is deterministic;
- startup reconciliation cleans only proven orphans.
- task pruning removes artifacts before foreign-key cascades.

### Phase 3: Implement authenticated HTTP adapter

Scope:

- add `aiohttp` as a runtime dependency;
- implement lifecycle, middleware, strict CORS, authentication, Host validation, request
  limits, multipart parsing, and endpoint handlers;
- generate and protect token and instance ID;
- map domain errors to the standard HTTP error contract;
- fail adapter startup independently when the port is occupied.

Primary files:

- `src/master/eagle/http.py`;
- `src/master/eagle/config.py`;
- `src/master/config.py`;
- `pyproject.toml`;
- `tests/test_eagle_http.py`;
- `tests/test_eagle_lifecycle.py`.

Exit criteria:

- authentication, unauthenticated strict preflight, CORS, Host, size, MIME, instance, and
  shutdown tests pass;
- accepted responses occur only after durable commit;
- adapter failure does not stop the rest of Master.

### Phase 4: Build extension shell, pairing, and page mappings

Scope:

- create the MV3 TypeScript package;
- add build, typecheck, lint, Vitest, and Playwright setup;
- implement toolbar activation and side panel;
- implement trusted credential storage and handshake;
- implement connection-state UI;
- implement page registration, correction, and removal;
- implement eligible task picker and `New task` default.

Primary files:

- `eagle/package.json`;
- `eagle/src/manifest.json`;
- `eagle/src/background/*`;
- `eagle/src/sidepanel/*`;
- `eagle/src/shared/*`.

Exit criteria:

- unpacked extension connects to a fake adapter;
- wrong token, instance, API version, and page registration states are clear;
- no content script is injected before a successful explicit activation.

This phase can proceed in parallel with backend phases using the frozen fixtures.

### Phase 5: Implement inspection and capture

Scope:

- dynamically inject the content script;
- implement hover selection and lock interception;
- implement stable selector chains, accessible-name extraction, and bounded element
  descriptor;
- implement document-scoped scene state and stale-frame detection;
- implement activation-generation tracking, zoom lookup, and capture serialization;
- implement overlay hiding and watchdog restoration;
- implement visible-tab capture and deterministic compositing;
- add selected-element outline and synthetic pointer.

Primary files:

- `eagle/src/content/inspector.ts`;
- `eagle/src/content/selector.ts`;
- `eagle/src/content/overlay.ts`;
- `eagle/src/sidepanel/compositor.ts`;
- `eagle/src/shared/geometry.ts`;
- extension unit and browser tests.

Exit criteria:

- DPR and browser-zoom E2E cases align;
- tab switch, activation-generation change, navigation, stale viewport, and unsupported-page
  cases fail safely;
- uploaded PNG contains no Eagle hover UI but includes target and pointer overlays.

### Phase 6: Add annotations and speech

Scope:

- implement rectangle, arrow, freehand, undo, and clear;
- enforce scene limits and pointer capture;
- preserve vector metadata;
- implement editable browser speech recognition;
- implement explicit send and keyboard shortcut;
- retain scene and draft after failure;
- reset into hover mode after acceptance.

Primary files:

- `eagle/src/content/annotations.ts`;
- `eagle/src/shared/scene.ts`;
- `eagle/src/sidepanel/speech.ts`;
- `eagle/src/sidepanel/controller.ts`;
- extension tests.

Exit criteria:

- all annotation types appear correctly in the composited PNG;
- speech final text remains editable and never auto-submits;
- denial and unsupported speech paths preserve text feedback.

### Phase 7: Integrate Planner and MasterApp

Scope:

- add Eagle adapter start and stop hooks to `MasterApp.start()` and `MasterApp.stop()`;
- extract `TaskSupervisor` from `_handle_input` inline task creation and
  `_resume_recovered_tasks` startup scan; centralize all queued-task claiming with atomic
  claims, duplicate prevention, and stale-claim handling;
- add Planner task-input checkpoints that return and install revised structured state;
- ensure Planner checkpoints coexist with the existing `_gather_input` WAITING flow;
- atomically close feedback admission before integration;
- grant workers read-only Eagle artifact access;
- emit applied events and update submission status;
- ensure recovery resets delivering inputs and resumes at-least-once delivery;
- fail pending inputs when their task fails or is cancelled;
- implement shutdown ordering: Eagle HTTP → drain requests → TaskSupervisor → Planners →
  sessions → Store;
- add lifecycle and planner integration tests.

Primary files:

- `src/master/app.py`;
- new `src/master/tasks/supervisor.py`;
- `src/master/roles/planner.py`;
- `tests/test_app_new.py`;
- `tests/test_planner.py`;
- `tests/test_eagle_planner_inputs.py`.

Exit criteria:

- `master run` starts Eagle adapter when `[eagle].enabled = true`;
- new Eagle tasks have at most one active Planner claim and launch normal Planner execution;
- existing `_handle_input` task creation routes through `TaskSupervisor`;
- active-task feedback updates executable Planner state at a checkpoint;
- integration closes feedback admission without a race;
- restart preserves and retries pending feedback with the same delivery ID;
- shutdown cannot lose a committed queued task or close Store under an active transaction;
- adapter-disabled behavior is unchanged.

### Phase 8: Retention, packaging, documentation, and release gate

Scope:

- add artifact retention to `HygieneService`;
- add extension icons and packaged build;
- document setup, token retrieval, page registration, and troubleshooting;
- run security review and complete acceptance matrix;
- verify no secrets or runtime artifacts are tracked;
- add `data/eagle/` to `.gitignore`.

Primary files:

- `src/master/hygiene/service.py` and tests;
- `README.md`;
- `eagle/README.md`;
- `.gitignore`;
- extension assets and packaging scripts.

Exit criteria:

- Python tests, Ruff, TypeScript typecheck, lint, unit tests, build, and browser E2E pass;
- a packaged extension completes the full local flow against a live Master;
- retention never removes active-task evidence;
- repository status contains no database, token, screenshot, or built-extension artifacts.

## 19. Verification Commands

Backend:

```bash
python -m pytest tests/test_db.py tests/test_events.py tests/test_eagle_models.py \
  tests/test_eagle_mappings.py tests/test_eagle_storage.py tests/test_eagle_service.py \
  tests/test_eagle_http.py tests/test_eagle_reconciliation.py \
  tests/test_eagle_planner_inputs.py tests/test_eagle_lifecycle.py -q
ruff check .
python -m pytest -q
```

Extension:

```bash
npm --prefix eagle run typecheck
npm --prefix eagle run lint
npm --prefix eagle run test
npm --prefix eagle run build
npm --prefix eagle run test:e2e
```

Live acceptance:

```bash
RUN_EAGLE_INTEGRATION=1 python -m pytest tests/test_eagle_integration.py -m integration -v
```

## 20. Shared-file Coordination

Eagle modifies files shared with ongoing feature work. Conflict risk:

| Risk | Files | Coordination rule |
|---|---|---|
| Critical | `src/master/app.py` | Eagle adds lifecycle hooks and extracts TaskSupervisor |
| High | `src/master/db/schema.py`, `src/master/db/store.py` | Migration runner and transaction safety affect all consumers |
| High | `src/master/events/types.py`, `src/master/events/bus.py` | New events and record/publish split |
| High | `src/master/roles/planner.py` | Task-input checkpoints and logger fix |
| Medium | `src/master/config.py`, `pyproject.toml` | Eagle config and runtime dependencies |
| Medium | `tests/test_events.py` | Exhaustive `EventType` assertion must be updated with Eagle events |
| Medium | `src/master/harness/brainstorm.py` | Uses Store and EventBus; affected by transaction/event changes |
| Medium | `src/master/hygiene/service.py` | Eagle retention added in Phase 8 |
| Low | `src/master/eagle/**`, `tests/test_eagle_*`, `eagle/**` | Safe for isolated implementation now |

## 21. Definition of Done

Eagle v1 is complete when:

1. A developer can pair Eagle with one local Master instance.
2. Eagle blocks inspection until the current page resolves to a registered Master project.
3. The developer can register, correct, and remove URL-to-project mappings.
4. Explicit inspect mode can hover and lock a top-level-page element without activating it.
5. Text and voice feedback are editable and explicitly submitted.
6. Visible-tab PNGs contain the selected element, synthetic pointer, and optional
   annotations at correct coordinates.
7. New-task and selected-task submissions bypass routing and target the mapped project
   deterministically.
8. Every accepted request is durable, idempotent, and recoverable.
9. Planner receives initial input and later feedback at least once with stable delivery IDs,
   while durable task, feedback, and rework state remains idempotent.
10. The extension shows accepted, applied, task, and failure status.
11. Unsupported pages, stale mappings, navigation, tab changes, adapter failures, and
    terminal tasks fail clearly without losing the draft.
12. All backend, extension, browser, migration, concurrency, and live integration checks
    pass.

## 22. Resolved Decisions

- Eagle integrates with the active `MasterApp`; no separate cutover step.
- Browser transport is authenticated loopback HTTP.
- Master page mappings are authoritative.
- Mapping uses normalized origin and longest path prefix.
- A project is mandatory; a task is optional.
- No task means direct new-task creation.
- A selected task means direct durable feedback.
- Both paths bypass the router.
- Feedback-eligible states: `queued`, `planning`, `running`, `reviewing`, `waiting`.
- Failed/cancelled tasks are rejected; the user creates a new task instead.
- Eagle's durable checkpoint feedback and the existing `_deliver_feedback` (router-classified,
  fire-and-forget to planner sessions) remain separate mechanisms.
- Feedback applies cooperatively at Planner checkpoints.
- Planner delivery is at least once; orchestration applications are idempotent by input ID.
- Feedback admission closes atomically before integration.
- `TaskSupervisor` subsumes `_resume_recovered_tasks` and inline task creation in
  `_handle_input`.
- Screenshot capture is visible viewport only.
- The native cursor is replaced by a synthetic marker.
- Screenshot compositing happens in the extension.
- Only the composited PNG is stored.
- Voice transcription uses Chrome speech recognition and explicit send.
- V1 inspection is top-level document only.
- Runtime artifacts live under `data/eagle/`.
