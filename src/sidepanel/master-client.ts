import type { HandshakeResponse, PageStatus, CaptureResponse } from '../shared/protocol';

export class MasterClient {
  constructor(
    private baseUrl: string,
    private token: string,
    private instanceId: string,
  ) {}

  private headers(mutation = false): Record<string, string> {
    const h: Record<string, string> = {
      Authorization: `Bearer ${this.token}`,
    };
    if (mutation) {
      h['X-Master-Instance-ID'] = this.instanceId;
    }
    return h;
  }

  async handshake(url: string): Promise<HandshakeResponse> {
    try {
      const resp = await fetch(`${this.baseUrl}/eagle/handshake`, {
        method: 'POST',
        headers: {
          ...this.headers(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ url }),
      });
      if (!resp.ok) {
        return { ok: false, error: `HTTP ${resp.status}` };
      }
      const data = await resp.json();
      return { ok: true, projects: data.projects };
    } catch (e) {
      return { ok: false, error: String(e) };
    }
  }

  async getPageStatus(url: string): Promise<PageStatus> {
    try {
      const resp = await fetch(
        `${this.baseUrl}/eagle/page-status?${new URLSearchParams({ url })}`,
        { headers: this.headers() },
      );
      if (!resp.ok) return { matched: false };
      return await resp.json();
    } catch {
      return { matched: false };
    }
  }

  async createMapping(
    url: string,
    pathPrefix: string,
    project: string,
  ): Promise<{ ok: boolean; error?: string }> {
    try {
      const resp = await fetch(`${this.baseUrl}/eagle/mappings`, {
        method: 'POST',
        headers: {
          ...this.headers(true),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ url, pathPrefix, project }),
      });
      if (!resp.ok) {
        return { ok: false, error: `HTTP ${resp.status}` };
      }
      return { ok: true };
    } catch (e) {
      return { ok: false, error: String(e) };
    }
  }

  async submitCapture(
    metadata: Record<string, unknown>,
    screenshotBlob: Blob,
  ): Promise<CaptureResponse> {
    try {
      const form = new FormData();
      form.append('metadata', JSON.stringify(metadata));
      form.append('screenshot', screenshotBlob, 'capture.png');

      const resp = await fetch(`${this.baseUrl}/eagle/captures`, {
        method: 'POST',
        headers: this.headers(true),
        body: form,
      });
      if (!resp.ok) {
        return { ok: false, error: `HTTP ${resp.status}` };
      }
      const data = await resp.json();
      return { ok: true, id: data.id };
    } catch (e) {
      return { ok: false, error: String(e) };
    }
  }
}
