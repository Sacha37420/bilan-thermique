import { expect, test } from '@playwright/test';
import { ouvrir, surveiller, unique } from './outils';

test('Un parc se crée, une liste sans adresse est refusée, et le réglage des recalculs est gardé', async ({ page }) => {
  const erreurs = surveiller(page);
  const parc = unique('Écoles');

  await ouvrir(page, 'parc');
  await page.getByLabel('Nom du parc').fill(parc);
  await page.getByRole('button', { name: 'Créer le parc' }).click();
  await expect(page.getByRole('heading', { level: 1, name: parc })).toBeVisible();

  // Sans adresse, ni RNB, ni position, rien ne peut être identifié : aucune analyse ne doit partir.
  await page.getByLabel('Importer un fichier CSV').setInputFiles({
    name: 'ecoles.csv', mimeType: 'text/csv', buffer: Buffer.from('nom;surface\nÉcole du bourg;850\n', 'utf-8'),
  });
  await expect(page.getByRole('alert')).toHaveText('Colonne « adresse », « rnb » ou « lat » + « lon » attendue.');
  const sections = page.getByRole('navigation', { name: 'Sections du parc' });
  await sections.getByRole('button', { name: 'Bâtiments', exact: true }).click();
  await expect(page.getByText('Ce parc ne contient encore aucun bâtiment.')).toBeVisible();

  await sections.getByRole('button', { name: 'Sources des données' }).click();
  const recalcul = page.getByRole('checkbox', { name: 'Recalcul automatique après une modification' });
  await expect(recalcul).toBeChecked();
  await recalcul.uncheck();
  await page.getByRole('button', { name: 'Enregistrer', exact: true }).click();
  await expect(page.getByText('Réglages enregistrés.')).toBeVisible();

  await page.reload();
  await expect(page.getByRole('heading', { level: 1, name: parc })).toBeVisible();
  await expect(recalcul).not.toBeChecked();
  await expect(page.getByRole('row').filter({ has: recalcul })).toContainText('réglage par défaut : activé');
  erreurs.verifier();
});
