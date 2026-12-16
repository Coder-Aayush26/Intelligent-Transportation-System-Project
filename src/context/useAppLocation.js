import { createContext, useContext } from 'react';

export const LocationContext = createContext(null);

export function useAppLocation() {
  const context = useContext(LocationContext);
  if (!context) {
    throw new Error('useAppLocation must be used within a LocationProvider');
  }
  return context;
}
