import { createEntityRegistry } from '#board-ui';
import { cardKind } from '../entities/cards/CardPopup';

export const entityRegistry = createEntityRegistry([cardKind]);
