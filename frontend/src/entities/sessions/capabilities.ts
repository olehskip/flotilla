import type { Capability, Session } from './model';

export const can = (session: Pick<Session, 'capabilities'>, capability: Capability) =>
  session.capabilities?.[capability] === true;

export const canShowAgents = (session: Session) =>
  can(session, 'subagents') || can(session, 'delegates');
