chrome.action.onClicked.addListener(async (tab) => {
  if (tab.id) {
    await chrome.sidePanel.open({ tabId: tab.id });
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg.type === 'CAPTURE_VISIBLE_TAB') {
    captureTab(msg.windowId).then(sendResponse);
    return true;
  }
  if (msg.type === 'INJECT_CONTENT_SCRIPT') {
    injectContentScript(msg.tabId).then(sendResponse);
    return true;
  }
});

async function captureTab(
  windowId: number,
): Promise<{ ok: boolean; dataUrl?: string; error?: string }> {
  try {
    const dataUrl = await chrome.tabs.captureVisibleTab(windowId, {
      format: 'png',
    });
    return { ok: true, dataUrl };
  } catch (e) {
    return { ok: false, error: String(e) };
  }
}

async function injectContentScript(
  tabId: number,
): Promise<{ ok: boolean; error?: string }> {
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ['content/inspector.js'],
    });
    return { ok: true };
  } catch (e) {
    return { ok: false, error: String(e) };
  }
}
