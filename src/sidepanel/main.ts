import { MasterClient } from './master-client';
import { compositeCapture } from './compositor';
import type { ElementDescriptor } from '../shared/protocol';

type ViewState =
  | 'setup'
  | 'connected'
  | 'unregistered'
  | 'inspecting'
  | 'uploading'
  | 'result';

const $ = <T extends HTMLElement>(id: string) =>
  document.getElementById(id) as T;

const views: Record<ViewState, HTMLElement> = {
  setup: $('view-setup'),
  connected: $('view-connected'),
  unregistered: $('view-unregistered'),
  inspecting: $('view-inspecting'),
  uploading: $('view-uploading'),
  result: $('view-result'),
};

let client: MasterClient | null = null;
let currentTabId: number | null = null;
let currentProject: string | null = null;
let lockedDescriptor: ElementDescriptor | null = null;
let projects: string[] = [];

function showView(state: ViewState): void {
  for (const [key, el] of Object.entries(views)) {
    el.hidden = key !== state;
  }
}

function generateInstanceId(): string {
  return `eagle-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

async function init(): Promise<void> {
  const stored = await chrome.storage.local.get(['adapterUrl', 'adapterToken']);
  if (stored.adapterUrl && stored.adapterToken) {
    $<HTMLInputElement>('input-url').value = stored.adapterUrl;
    $<HTMLInputElement>('input-token').value = stored.adapterToken;
    await connect(stored.adapterUrl, stored.adapterToken);
  } else {
    showView('setup');
  }
}

async function connect(url: string, token: string): Promise<void> {
  const instanceId = generateInstanceId();
  client = new MasterClient(url, token, instanceId);

  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id || !tab.url) {
    showError('setup-error', 'No active tab');
    showView('setup');
    return;
  }

  currentTabId = tab.id;
  const result = await client.handshake(tab.url);

  if (!result.ok) {
    showError('setup-error', result.error ?? 'Connection failed');
    client = null;
    showView('setup');
    return;
  }

  projects = result.projects ?? [];
  await chrome.storage.local.set({ adapterUrl: url, adapterToken: token });
  await checkPageStatus(tab.url);
}

async function checkPageStatus(url: string): Promise<void> {
  if (!client) return;

  const status = await client.getPageStatus(url);
  if (status.matched) {
    currentProject = status.project ?? null;
    $('connected-project').textContent = currentProject ?? 'Connected';
    $('inspecting-project').textContent = currentProject ?? 'Connected';
    await enterInspectMode();
  } else {
    populateProjectDropdown();
    $<HTMLInputElement>('input-path-prefix').value = new URL(url).pathname;
    showView('unregistered');
  }
}

function populateProjectDropdown(): void {
  const select = $<HTMLSelectElement>('select-project');
  select.innerHTML = '';
  for (const p of projects) {
    const opt = document.createElement('option');
    opt.value = p;
    opt.textContent = p;
    select.appendChild(opt);
  }
}

async function enterInspectMode(): Promise<void> {
  if (currentTabId === null) return;

  // Inject content script
  const injectResult = await chrome.runtime.sendMessage({
    type: 'INJECT_CONTENT_SCRIPT',
    tabId: currentTabId,
  });

  if (!injectResult?.ok) {
    showError('setup-error', 'Failed to inject inspector');
    showView('setup');
    return;
  }

  // Enable inspect mode
  await chrome.tabs.sendMessage(currentTabId, {
    type: 'SET_INSPECT_MODE',
    enabled: true,
  });

  lockedDescriptor = null;
  $<HTMLTextAreaElement>('input-feedback').disabled = true;
  $<HTMLTextAreaElement>('input-feedback').value = '';
  $<HTMLButtonElement>('btn-send').disabled = true;
  $('btn-reset').hidden = true;
  $('element-info').hidden = true;
  showView('inspecting');
}

function showElementInfo(desc: ElementDescriptor): void {
  lockedDescriptor = desc;

  let tagLabel = `<${desc.tag}>`;
  if (desc.role) tagLabel += ` [${desc.role}]`;
  $('el-tag').textContent = tagLabel;

  $('el-name').textContent = desc.accessibleName
    ? `"${desc.accessibleName}"`
    : '';
  $('el-selector').textContent = desc.selectorChain.join(' > ');

  $('element-info').hidden = false;
  $<HTMLTextAreaElement>('input-feedback').disabled = false;
  $<HTMLButtonElement>('btn-send').disabled = false;
  $('btn-reset').hidden = false;
  $<HTMLTextAreaElement>('input-feedback').focus();
}

async function handleSend(): Promise<void> {
  if (!client || !lockedDescriptor || currentTabId === null) return;

  const feedback = $<HTMLTextAreaElement>('input-feedback').value.trim();
  if (!feedback) {
    $<HTMLTextAreaElement>('input-feedback').focus();
    return;
  }

  showView('uploading');

  try {
    // Prepare capture (hides overlay)
    const prepResult = await chrome.tabs.sendMessage(currentTabId, {
      type: 'PREPARE_CAPTURE',
    });
    if (!prepResult?.ok) throw new Error('Failed to prepare capture');

    const scene = prepResult.scene;

    // Capture screenshot via service worker
    const window = await chrome.windows.getCurrent();
    const captureResult = await chrome.runtime.sendMessage({
      type: 'CAPTURE_VISIBLE_TAB',
      windowId: window.id,
    });

    // Restore overlay
    await chrome.tabs.sendMessage(currentTabId, {
      type: 'CAPTURE_FINISHED',
    });

    if (!captureResult?.ok) throw new Error(captureResult?.error ?? 'Capture failed');

    // Composite screenshot
    const blob = await compositeCapture(
      captureResult.dataUrl,
      scene.rect,
      scene.pointer,
      scene.viewportWidth,
      scene.viewportHeight,
    );

    // Submit
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const metadata = {
      url: tab?.url,
      feedback,
      element: lockedDescriptor,
      timestamp: new Date().toISOString(),
      project: currentProject,
    };

    const submitResult = await client.submitCapture(metadata, blob);

    if (submitResult.ok) {
      showResult(true, 'Feedback sent');
    } else {
      showResult(false, submitResult.error ?? 'Upload failed');
    }
  } catch (e) {
    showResult(false, String(e));
  }
}

function showResult(success: boolean, message: string): void {
  const el = $('result-message');
  el.textContent = message;
  el.className = success ? 'success' : 'error';
  showView('result');

  if (success) {
    setTimeout(() => enterInspectMode(), 2000);
  }
}

function showError(elId: string, message: string): void {
  const el = $(elId);
  el.textContent = message;
  el.hidden = false;
}

// Event listeners

$('btn-connect').addEventListener('click', () => {
  const url = $<HTMLInputElement>('input-url').value.trim();
  const token = $<HTMLInputElement>('input-token').value.trim();
  if (!url || !token) return;
  $('setup-error').hidden = true;
  connect(url, token);
});

$('btn-disconnect').addEventListener('click', async () => {
  client = null;
  currentProject = null;
  if (currentTabId !== null) {
    try {
      await chrome.tabs.sendMessage(currentTabId, {
        type: 'SET_INSPECT_MODE',
        enabled: false,
      });
    } catch {
      // Tab may have navigated away
    }
  }
  await chrome.storage.local.remove(['adapterUrl', 'adapterToken']);
  showView('setup');
});

$('btn-register').addEventListener('click', async () => {
  if (!client) return;
  const project = $<HTMLSelectElement>('select-project').value;
  const pathPrefix = $<HTMLInputElement>('input-path-prefix').value.trim();
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.url) return;

  $('register-error').hidden = true;
  const result = await client.createMapping(tab.url, pathPrefix, project);
  if (result.ok) {
    currentProject = project;
    await enterInspectMode();
  } else {
    showError('register-error', result.error ?? 'Registration failed');
  }
});

$('btn-send').addEventListener('click', handleSend);

$('btn-reset').addEventListener('click', async () => {
  if (currentTabId !== null) {
    await chrome.tabs.sendMessage(currentTabId, {
      type: 'SET_INSPECT_MODE',
      enabled: true,
    });
  }
  lockedDescriptor = null;
  $<HTMLTextAreaElement>('input-feedback').disabled = true;
  $<HTMLTextAreaElement>('input-feedback').value = '';
  $<HTMLButtonElement>('btn-send').disabled = true;
  $('btn-reset').hidden = true;
  $('element-info').hidden = true;
});

// Listen for content script state changes
chrome.runtime.onMessage.addListener((msg) => {
  if (msg.type === 'CONTENT_STATE_CHANGED' && msg.state === 'locked') {
    showElementInfo(msg.descriptor as ElementDescriptor);
  }
});

init();
