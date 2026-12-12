/** Types propres à l'onglet IA (chantier bt-navigation). */

export interface McpTok { id: number; name: string; prefix: string; scope: string; building_id: number | null;
  portfolio_id: number | null; expires_at: string; last_used_at: string | null; revoked: boolean; }
export interface McpInfo { url: string; claude: string; vibe: string; }
/** GET ai-settings/ (chantier modal-ia) : l'IA de l'app est celle du lab ; `manage_url` mène à « Mes IA » d'oauth-hub. */
export interface IaReglages { provider: string; label: string; manage_url: string; }

/** Document d'un bâtiment (même forme que GET batiments/<id>/documents/). */
export interface DocBat { id: number; kind: string; filename: string; size_bytes: number; n_pages: number; pages_with_text: number[];
  stored: boolean; note?: string | null; }

/** GET parcs/<id>/documents/ (contrat § 2.5). */
export interface DocsParcLigne { building_id: number; building_name: string; documents: DocBat[]; propositions_en_attente: number; }

/** Fichier en attente d'envoi (import pour tout le parc). */
export interface EnvoiFichier { cle: number; fichier: File; batiment: number | null; etat: 'attente' | 'envoi' | 'ok' | 'erreur'; message: string; }
