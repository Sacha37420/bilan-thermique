import { Component, OnInit, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { DatePipe } from '@angular/common';
import { RefonteApiService } from '../../core/refonte-api.service';
import { IaReglages, McpInfo, McpTok } from './ia.types';

/** Onglet IA › votre IA : l'IA du lab (Modal, par oauth-hub — chantier modal-ia ; plus aucune clé saisie ici) et les
 *  jetons personnels du serveur MCP (Claude Code, Mistral Vibe), inchangés. */
@Component({
  selector: 'app-ia-cles',
  standalone: true,
  imports: [FormsModule, DatePipe],
  styles: [`
    .etat { font-size: var(--text-lg); margin: 0 0 var(--space-3); }
    .grow { flex: 1 1 18rem; }
    .fourn { border-top: 1px solid var(--border); padding-top: var(--space-3); margin-top: var(--space-3); }
    .fourn h3 { margin: 0 0 var(--space-2); font-size: var(--text-base); display: flex; gap: var(--space-2); align-items: center; flex-wrap: wrap; }
    pre, code.long { white-space: pre-wrap; word-break: break-all; }
    details { margin-top: var(--space-3); }
    summary { cursor: pointer; min-height: 44px; display: flex; align-items: center; font-weight: 600; }
  `],
  template: `
    <section class="rf-card" aria-labelledby="ia-cles">
      <div class="rf-card-head"><h2 id="ia-cles">1. Votre IA</h2></div>
      <p class="etat">L'IA de bilan-thermique est celle du lab : un modèle ouvert, sur <strong>votre</strong> compte Modal.</p>
      <p class="rf-hint">L'IA lit les documents d'un bâtiment (DPE, audit, factures) et <strong>propose</strong> des valeurs, que vous
        validez une à une. Elle ne calcule jamais la physique. Elle tourne sur votre compte Modal, que vous activez une fois pour
        cette application dans oauth-hub ; aucune clé n'est saisie ni gardée ici.</p>
      <p><a class="rf-btn primary" [href]="manageUrl()">Activer l'IA de cette application</a></p>
      @if (error()) { <p class="rf-error" role="alert">{{ error() }}</p> }
        <div class="fourn">
          <h3>Avec votre abonnement : Claude Code ou Mistral Vibe</h3>
          <p class="rf-hint">Reliez votre assistant à l'app avec un jeton personnel : il lit la fiche, les résultats et les documents,
            lance les calculs et <strong>propose</strong> des valeurs ; il ne les applique qu'avec un jeton « lire et proposer » et votre accord.</p>
          <div class="rf-row">
            <label class="rf-field"><span>Nom du jeton</span><input type="text" [(ngModel)]="tokNom" maxlength="80" aria-label="Nom du jeton"></label>
            <label class="rf-field"><span>Ce qu'il permet</span><select [(ngModel)]="tokPortee" aria-label="Portée du jeton">
              <option value="lire">lire seulement</option><option value="ecrire">lire, calculer, proposer et appliquer</option></select></label>
            <label class="rf-field" style="min-width: 6rem"><span>Durée (jours, 90 au plus)</span>
              <input type="number" min="1" max="90" [(ngModel)]="tokJours" aria-label="Durée du jeton en jours"></label>
            <button type="button" class="rf-btn primary" (click)="creerJeton()" [disabled]="!tokNom.trim()">Créer un jeton</button>
          </div>
          @if (nouveauJeton()) {
            <div class="rf-card" role="status">
              <p><strong>Copiez ce jeton maintenant : il ne sera plus jamais affiché.</strong></p>
              <code class="rf-code long">{{ nouveauJeton() }}</code>
            </div>
          }
          @if (jetons().length) {
            <div class="rf-table-wrap"><table class="rf-table">
              <thead><tr><th>Jeton</th><th>Permet</th><th>Expire</th><th>Dernier usage</th><th></th></tr></thead>
              <tbody>
                @for (t of jetons(); track t.id) {
                  <tr><td>{{ t.name }} <code>{{ t.prefix }}…</code></td><td>{{ t.scope === 'ecrire' ? 'lire et proposer' : 'lire' }}</td>
                    <td>{{ t.expires_at | date:'dd/MM/yyyy' }}</td><td>{{ t.last_used_at ? (t.last_used_at | date:'dd/MM/yyyy HH:mm') : 'jamais' }}</td>
                    <td>@if (t.revoked) { <span class="rf-badge m-defaut">révoqué</span> }
                      @else { <button type="button" class="rf-btn danger" (click)="revoquer(t)" [attr.aria-label]="'Révoquer ' + t.name">Révoquer</button> }</td></tr>
                }
              </tbody></table></div>
          }
          @if (info(); as i) {
            <details><summary>Détails techniques : commandes de connexion</summary>
              <p class="rf-hint">Adresse du serveur : <code class="long">{{ i.url }}</code></p>
              <p class="rf-hint">Claude Code :</p><pre class="rf-code">{{ avecJeton(i.claude) }}</pre>
              <p class="rf-hint">Mistral Vibe :</p><pre class="rf-code">{{ avecJeton(i.vibe) }}</pre>
            </details>
          }
        </div>
    </section>
  `,
})
export class IaClesComponent implements OnInit {
  private rf = inject(RefonteApiService);
  /** Lien vers « Mes IA » d'oauth-hub (chemin absolu de l'origine du lab ; jamais d'appel à oauth-hub d'ici). */
  manageUrl = signal('/oauth-hub/ai?app=bilan-thermique');
  error = signal('');
  jetons = signal<McpTok[]>([]);
  info = signal<McpInfo | null>(null);
  nouveauJeton = signal('');
  tokNom = 'Claude Code';
  tokPortee = 'lire';
  tokJours = 30;

  ngOnInit(): void { this.charger(); this.chargerJetons(); }

  charger(): void {
    this.rf.get<IaReglages>('/ai-settings/').subscribe({ next: s => { if (s?.manage_url) this.manageUrl.set(s.manage_url); } });
  }

  chargerJetons(): void {
    this.rf.get<McpTok[]>('/mcp-tokens/').subscribe({ next: t => this.jetons.set(t), error: () => this.jetons.set([]) });
    this.rf.get<McpInfo>('/mcp/info/').subscribe({ next: i => this.info.set(i), error: () => this.info.set(null) });
  }

  creerJeton(): void {
    this.error.set(''); this.nouveauJeton.set('');
    this.rf.post<McpTok & { token: string }>('/mcp-tokens/', { name: this.tokNom, scope: this.tokPortee, days: Number(this.tokJours) })
      .subscribe({ next: t => { this.nouveauJeton.set(t.token); this.chargerJetons(); },
                   error: e => this.error.set(e?.error?.error ?? 'Jeton refusé.') });
  }

  revoquer(t: McpTok): void {
    this.rf.del(`/mcp-tokens/${t.id}/`).subscribe({ next: () => { this.nouveauJeton.set(''); this.chargerJetons(); } });
  }

  avecJeton(cmd: string): string { return this.nouveauJeton() ? cmd.replace('<JETON>', this.nouveauJeton()) : cmd; }
}
