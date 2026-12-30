/**
 * Mise en place commune aux parcours de bilan-thermique : un bâtiment dont le bilan se calcule à la main.
 *
 * Tout ce qui sortirait du lab est évité : le bâtiment est créé par l'API (l'import par l'écran lance la
 * collecte BAN / BDNB / IGN / PVGIS) et sa météo est un fichier fabriqué ici. Les recalculs automatiques du
 * parc sont coupés : le calcul détaillé et les bouquets occuperaient l'hôte plusieurs minutes.
 */
import { expect, type Locator, type Page } from '@playwright/test';
import { ouvrir, unique } from './outils';

const API = process.env.ESSAI_API_URL ?? '';

export type Appel = <T = { id: number }>(methode: string, chemin: string, corps?: unknown) => Promise<T>;

/** Ouvre l'app et rend un appel d'API fait par la page elle-même, avec le jeton qu'elle vient d'utiliser. */
export async function ouvrirAvecApi(page: Page): Promise<Appel> {
  const requete = page.waitForRequest((r) => r.url().startsWith(API) && !!r.headers()['authorization']);
  await ouvrir(page, 'parc');
  const jeton = (await requete).headers()['authorization'];
  return (methode, route, corps) => page.evaluate(async ({ url, methode, jeton, corps }) => {
    const r = await fetch(url, {
      method: methode, headers: { Authorization: jeton, 'Content-Type': 'application/json' },
      body: corps === undefined ? undefined : JSON.stringify(corps),
    });
    const texte = await r.text();
    if (!r.ok) throw new Error(`${methode} ${url} : ${r.status} ${texte.slice(0, 300)}`);
    return texte ? JSON.parse(texte) : null;
  }, { url: `${API}api/${route}`, methode, jeton, corps });
}

/**
 * Pavillon d'un niveau, 100 m² au sol, 3 m de haut, sans soleil ni apports internes, sur local chauffé :
 *   murs 90 m² × 1,0 + baies 30 m² × 2,0 + toiture 100 m² × 0,5 + air 0,34 × 0,5 vol/h × 250 m³ = 242,5 W/K.
 * À 9 °C dehors et 19 °C dedans toute l'année (8 760 h) : 242,5 × 10 × 8,76 = 21 243 kWh, soit 212 kWh/m².
 * Avec des murs à 0,2 W/m²·K : 170,5 W/K, 14 936 kWh, 149 kWh/m².
 */
const FICHE: Record<string, string | number> = {
  'identite.usage': 'maison', 'identite.surface_m2': 100, 'identite.niveaux': 1, 'identite.hauteur_m': 3,
  'identite.emprise_m2': 100, 'identite.mitoyennete': 0,
  'mur.u': 1.0, 'toiture.u': 0.5, 'toiture.type': 'terrasse', 'plancher.type': 'local_chauffe',
  'baies.uw': 2.0, 'baies.ratio_N': 0.25, 'baies.ratio_E': 0.25, 'baies.ratio_S': 0.25, 'baies.ratio_O': 0.25,
  'ventilation.type': 'naturelle', 'ventilation.debit_vol_h': 0.5, 'ventilation.n50': 6,
  'usage.apports_w_m2': 0, 'usage.consigne_chauffage_c': 19,
};

/** Ni calcul détaillé, ni bouquets, ni relevé LiDAR : plusieurs minutes de calcul, et des services extérieurs. */
export const CALCULS_LEGERS = { 'calcul.n2': false, 'calcul.potentiels': false, 'environnement.mode': 'manuel' };

export interface Pavillon { parc: number; id: number; nom: string }

export async function creerPavillon(api: Appel): Promise<Pavillon> {
  const parc = (await api('POST', 'parcs/', { name: unique('Parc') })).id;
  await api('PUT', `parcs/${parc}/reglages/orchestration/`, { surcharges: { ...CALCULS_LEGERS, 'calcul.recalcul_auto': false } });
  const nom = unique('Pavillon');
  const { id } = await api('POST', 'batiments/', { name: nom, georef_lat: 47.39, georef_lon: 0.69 });
  await api('POST', `parcs/${parc}/rattacher/`, { building_id: id });
  for (const [key, value] of Object.entries(FICHE)) await api('POST', `batiments/${id}/faits/`, { key, value, method: 'declare' });
  return { parc, id, nom };
}

/**
 * Une année à 9 °C sans soleil. Le vent n'entre pas dans le bilan mensuel : tiré au hasard, il donne une série
 * nouvelle ; fixé, la même série qu'au passage précédent, importée alors par un autre compte.
 */
export function anneeConstante(vent?: number): string {
  const debut = Date.UTC(2023, 0, 1);
  const lignes = ['date,t_ext,dni,dhi,vent'];
  for (let h = 0; h < 8760; h++) {
    lignes.push(`${new Date(debut + h * 3_600_000).toISOString().slice(0, 19)}Z,9,0,0,${(vent ?? Math.random() * 8).toFixed(2)}`);
  }
  return lignes.join('\n');
}

export async function poserMeteo(api: Appel, id: number): Promise<void> {
  const jeu = await api('POST', 'meteo/importer/', { format: 'csv', content: anneeConstante(), batiment: id, label: unique('Météo') });
  await api('PUT', `batiments/${id}/meteo/`, { dataset_id: jeu.id });
}

export function adresse(onglet: 'batiment' | 'calculs', b: Pavillon, vue: string): string {
  return `${onglet}?p=${b.parc}&b=${b.id}&vue=${vue}`;
}

/** Carte « Résultat — Mensuel (N0) » de l'onglet Calculs. */
export function resultat(page: Page): Locator {
  return page.getByRole('region', { name: 'Résultat — Mensuel (N0)' });
}

export async function verifierBesoin(page: Page, parM2: string, total: RegExp, timeout = 15_000): Promise<void> {
  const chiffre = (titre: string) => resultat(page).locator('.rf-kpi')
    .filter({ has: page.getByText(titre, { exact: true }) }).locator('strong');
  await expect(chiffre('Besoin de chauffage')).toHaveText(parM2, { timeout });
  await expect(chiffre('Besoin total')).toHaveText(total);
}

/** Ligne « U des murs » ; la casse compte, « Matériau des murs » contenant aussi « u des murs ». */
export function ligneMurs(page: Page): Locator {
  return page.getByRole('row').filter({ hasText: /U des murs/ });
}

/** Corrige « U des murs » depuis les données du bâtiment, sans juger de la réponse. */
export async function corrigerMurs(page: Page, u: string): Promise<void> {
  const champ = page.getByRole('spinbutton', { name: 'U des murs' });
  await champ.fill(u);
  await page.getByRole('row').filter({ has: champ }).getByRole('button', { name: 'Enregistrer' }).click();
}
