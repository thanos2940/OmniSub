import { createContext, useContext } from 'react';

export const FieldContext = createContext(null);

export function useFieldControl() {
    return useContext(FieldContext);
}
