import { expect, test } from '@playwright/test';
import { ouvrir, surveiller, unique } from './outils';
import { CALCULS_LEGERS, adresse, anneeConstante, corrigerMurs, creerPavillon, ligneMurs, ouvrirAvecApi, poserMeteo, resultat, verifierBesoin } from './aides';

test('Avec sa propre météo, le besoin de chauffage d’un pavillon tombe juste : 212 kWh/m² par an', async ({ page }) => {
  const erreurs = surveiller(page);
  const api = await ouvrirAvecApi(page);
  const pavillon = await creerPavillon(api);
  const fichier = `${unique('meteo').replace(' ', '-')}.csv`;

  await ouvrir(page, adresse('batiment', pavillon, 'meteo'));
  await page.getByText('Ajouter une météo', { exact: true }).click();
  const depot = page.getByLabel('Importer EPW / CSV');
  await depot.setInputFiles({ name: 'trop-court.csv', mimeType: 'text/csv', buffer: Buffer.from('date,t_ext,dni,dhi\n2023-01-01T00:00:00Z,9,0,0\n') });
  await expect(page.getByRole('alert')).toHaveText('Au moins 24 heures attendues.');

  // Toujours la même série : d'autres comptes l'ont déjà importée, elle doit paraître quand même sous mon nom.
  await depot.setInputFiles({ name: fichier, mimeType: 'text/csv', buffer: Buffer.from(anneeConstante(3)) });
  const jeu = page.getByRole('row').filter({ hasText: fichier });
  // 9 °C de moins que 18 °C pendant 365 jours : 3 285 degrés-jours.
  await expect(jeu.getByRole('cell').nth(3)).toHaveText(/^3\s285$/);
  const choisie = page.waitForResponse((r) => r.request().method() === 'PUT' && r.url().endsWith(`/batiments/${pavillon.id}/meteo/`));
  await jeu.getByRole('radio', { name: `Utiliser ${fichier}` }).check();
  expect((await choisie).status()).toBe(200);

  await ouvrir(page, `${adresse('calculs', pavillon, 'simulation')}&type=N0`);
  await page.getByRole('button', { name: 'Lancer la simulation' }).click();
  await verifierBesoin(page, '212', /^21\s243$/);

  await page.reload();
  await verifierBesoin(page, '212', /^21\s243$/);
  await expect(resultat(page)).toContainText('8760 h');
  erreurs.verifier();
});

test('Isoler les murs périme le résultat, et le nouveau calcul passe de 212 à 149 kWh/m²', async ({ page }) => {
  const erreurs = surveiller(page);
  const api = await ouvrirAvecApi(page);
  const pavillon = await creerPavillon(api);
  await poserMeteo(api, pavillon.id);
  await api('POST', `batiments/${pavillon.id}/calculer/`, { niveaux: ['N0'] });

  await ouvrir(page, adresse('batiment', pavillon, 'donnees'));
  await page.getByRole('button', { name: 'Corriger — U des murs' }).click();
  await corrigerMurs(page, '9');
  await expect(page.getByRole('alert')).toContainText('hors de la plage plausible');
  await corrigerMurs(page, '0.2');
  await expect(ligneMurs(page)).toContainText('0,2 W/m²·K');

  await ouvrir(page, `${adresse('calculs', pavillon, 'simulation')}&type=N0`);
  await verifierBesoin(page, '212', /^21\s243$/);
  await expect(resultat(page)).toContainText('à refaire');

  await page.getByRole('button', { name: 'Lancer la simulation' }).click();
  await verifierBesoin(page, '149', /^14\s936$/);
  await expect(resultat(page)).not.toContainText('à refaire');
  erreurs.verifier();
});

test('Une donnée corrigée relance d’elle-même le calcul mensuel, sans que personne le demande', async ({ page }) => {
  const erreurs = surveiller(page);
  const api = await ouvrirAvecApi(page);
  const pavillon = await creerPavillon(api);
  await poserMeteo(api, pavillon.id);
  // Seuls les calculs rapides restent automatiques, 5 s après la dernière modification (le minimum permis).
  await api('PUT', `parcs/${pavillon.parc}/reglages/orchestration/`, {
    surcharges: { ...CALCULS_LEGERS, 'calcul.recalcul_delai_s': 5 },
  });

  await ouvrir(page, adresse('batiment', pavillon, 'donnees'));
  await page.getByRole('button', { name: 'Corriger — U des murs' }).click();
  await corrigerMurs(page, '0.2');
  await expect(ligneMurs(page)).toContainText('0,2 W/m²·K');

  await ouvrir(page, `${adresse('calculs', pavillon, 'simulation')}&type=N0`);
  // 5 s de regroupement, le calcul en file, puis la relecture périodique de l'écran.
  await verifierBesoin(page, '149', /^14\s936$/, 30_000);
  await expect(page.getByText('Tous les calculs sont à jour.')).toBeVisible({ timeout: 15_000 });
  erreurs.verifier();
});
