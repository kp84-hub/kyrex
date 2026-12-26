import { createContext } from 'react';

export const AccountProfile = createContext(null);

// Migrated profiles defaulted to the login and have no chosen timezone.
export function preferredName(account) {
  const name = account?.name?.trim() || '';
  if (!account?.timezone && name === account?.owner) return '';
  return name;
}
