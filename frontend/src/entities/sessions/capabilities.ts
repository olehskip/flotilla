import type { Capability, Session } from './model';

export const can = (session: Pick<Session, 'capabilities'>, capability: Capability) =>
  session.capabilities?.[capability] === true;
