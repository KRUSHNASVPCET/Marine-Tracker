import type { AuthPayload } from './auth';

// Augment Express Request with the authenticated user (set by `authenticate`).
declare global {
  namespace Express {
    interface Request {
      user?: AuthPayload;
    }
  }
}

export {};
