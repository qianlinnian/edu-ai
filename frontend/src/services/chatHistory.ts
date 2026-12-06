import type { PersistedSession, PersistedMessage } from '../hooks/useChatSession'

/** A late history read must not overwrite messages accepted after it started. */
export function applyEmptySessionHistory(
  session: PersistedSession, serverId: number, messages: PersistedMessage[],
): PersistedSession {
  return session.serverSessionId === serverId && session.messages.length === 0
    ? { ...session, messages } : session
}
