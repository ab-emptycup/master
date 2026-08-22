import type { Rect, Point } from './geometry';

export interface ElementDescriptor {
  tag: string;
  role: string | null;
  accessibleName: string | null;
  text: string | null;
  selectorChain: string[];
  rect: Rect;
  pointer: Point;
}

export type MessageType =
  | 'SET_INSPECT_MODE'
  | 'PREPARE_CAPTURE'
  | 'CAPTURE_FINISHED'
  | 'CAPTURE_VISIBLE_TAB'
  | 'INJECT_CONTENT_SCRIPT'
  | 'CONTENT_STATE_CHANGED'
  | 'GET_SELECTION';

export interface Message {
  type: MessageType;
  [key: string]: unknown;
}

export interface HandshakeResponse {
  ok: boolean;
  projects?: string[];
  error?: string;
}

export interface PageStatus {
  matched: boolean;
  project?: string;
  pathPrefix?: string;
}

export interface CaptureResponse {
  ok: boolean;
  id?: string;
  error?: string;
}
