import json
import logging
import re
import requests
from datetime import datetime
from markupsafe import Markup
from werkzeug.urls import url_quote
import psycopg2
from odoo import models, api, fields, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Codes TVA reconnus par la FNE (ordre : du plus spécifique au plus général)
FNE_TVA_CODES = ['TVAD', 'TVAC', 'TVAB', 'TVA']


def _detect_fne_vat_code(tax):
    """Retourne le code TVA FNE correspondant à une taxe Odoo, ou None.

    Stratégie (par priorité) :
    0. Champ « Code FNE » renseigné sur la taxe
    1. Code FNE explicite dans le nom ou le groupe (TVA/TVAB/TVAC/TVAD)
    2. Marqueur VAT/TVA présent → mapping par taux + suffixe du nom
       - 18 %          → TVA
       - 9 %           → TVAB
       - 0 % sans code explicite → aucun code (ligne bloquée : choisir TVAC ou TVAD)
    """
    # Code FNE saisi explicitement sur la taxe : toujours prioritaire.
    explicit = getattr(tax, 'fne_tax_code', False)
    if explicit:
        return explicit
    group_name = (tax.tax_group_id.name or '').upper() if tax.tax_group_id else ''
    tax_name = (tax.name or '').upper()
    combined = group_name + ' ' + tax_name

    # Priorité 1 : code FNE explicite dans le nom / groupe
    for code in FNE_TVA_CODES:
        if code in combined:
            return code

    # Priorité 2 : mapping par taux — fonctionne quelle que soit la langue de l'interface
    if tax.amount_type != 'percent':
        return None

    rate = float(tax.amount or 0)
    if rate == 18.0:
        return 'TVA'
    if rate == 9.0:
        return 'TVAB'
    if rate == 0.0:
        # Taxe à 0 % sans code explicite : on ne devine plus (TVAC et TVAD n'ont
        # pas le même sens fiscal). L'utilisateur doit renseigner le « Code FNE ».
        return None

    return None

PAYMENT_METHOD_MAPPING = {
    'card': 'card',
    'cheque': 'check',
    'check': 'check',
    'espece': 'cash',
    'cash': 'cash',
    'mobile_money': 'mobile-money',
    'mobile-money': 'mobile-money',
    'virement': 'transfer',
    'transfer': 'transfer',
    'deferred': 'deferred',
    'a_terme': 'deferred',
    'a terme': 'deferred',
}


def _clean_str(val):
    if isinstance(val, str):
        return val.encode("utf-8", errors="ignore").decode("utf-8")
    return val


def _truncate(s, n=255):
    s = _clean_str(s) or ""
    return s.replace('\n', ' ').replace('\r', ' ')[:n]


def _normalize_uom(val):
    if not val:
        return "pcs"
    val_lower = val.lower().strip()
    mapping = {
        'unité': 'pcs', 'unite': 'pcs', 'unité(s)': 'pcs', 'unites': 'pcs',
        'u': 'pcs', 'unit': 'pcs', 'units': 'pcs', 'piece': 'pcs', 'pièce': 'pcs',
        'kg': 'kg', 'kilogramme': 'kg', 'kilo': 'kg',
        'litre': 'l', 'litres': 'l',
        'mètre': 'm', 'metre': 'm',
        'heure': 'h', 'heures': 'h', 'forfait': 'h',
        'set': 'set', 'lot': 'set',
    }
    for key, fne_val in mapping.items():
        if key in val_lower:
            return fne_val
    clean = ''.join(c for c in val if c.isalnum())
    return clean[:10] if clean else "pcs"


class AccountMoveLine(models.Model):
    _inherit = 'account.move.line'

    fne_item_id = fields.Char(string="Item ID FNE", copy=False)
    fne_refund_item_id = fields.Char(
        string="Item FNE remboursé", copy=False, readonly=True,
        help="Sur une ligne d'avoir : identifiant de l'article FNE de la facture d'origine "
             "effectivement remboursé lors de la certification de l'avoir.",
    )


class AccountMove(models.Model):
    _inherit = 'account.move'

    fne_sent = fields.Boolean(string="Certifier la facture", default=False, copy=False)
    fne_reference_dgi = fields.Char(string="Référence DGI", readonly=True, copy=False)
    fne_verification_url = fields.Char(string="Lien vérification DGI", readonly=True, copy=False)
    invoice_id_from_fne = fields.Char(string="ID FNE", readonly=True, copy=False)
    fne_warning = fields.Boolean(string="Avertissement FNE", readonly=True, copy=False)
    fne_balance_sticker = fields.Integer(string="Solde sticker FNE", readonly=True, copy=False)
    fne_datetime = fields.Datetime(string="Date de certification FNE", readonly=True, copy=False)
    fne_qr_img = fields.Html(string="QR code FNE", compute='_compute_fne_qr_img', sanitize=False)
    fne_mode = fields.Char(compute='_compute_fne_mode', string="Mode FNE")
    modes_paiement = fields.Selection(
        selection=[
            ('mobile_money', 'Mobile Money'),
            ('espece', 'Espèces'),
            ('virement', 'Virement Bancaire'),
            ('cheque', 'Chèque'),
            ('deferred', 'A terme'),
            ('card', 'Carte Bancaire'),
        ],
        string="Methode de paiement",
        copy=False,
        help="Obligatoire pour la certification FNE : à choisir sur chaque facture.",
    )
    fne_error = fields.Text(string="Dernière erreur FNE", readonly=True, copy=False)
    fne_blocking_text = fields.Text(
        string="Points à corriger avant l'envoi FNE",
        compute='_compute_fne_blocking_text',
    )

    fne_objet_marche = fields.Char(
        string="Objet du marché",
        copy=False,
        help="Envoyé à la FNE dans le champ « Message commercial » "
             "(commercialMessage) sous la forme « Objet du marché : … ».",
    )

    @api.depends(
        'move_type', 'state', 'fne_sent', 'partner_id.phone', 'partner_id.email',
        'partner_id.vat', 'partner_id.templateFne', 'modes_paiement',
        'invoice_line_ids.tax_ids', 'invoice_line_ids.fne_item_id',
        'reversed_entry_id.fne_sent',
    )
    def _compute_fne_blocking_text(self):
        for move in self:
            if move.move_type in ('out_invoice', 'out_refund') and move.state == 'posted' and not move.fne_sent:
                move.fne_blocking_text = "\n".join(move._fne_validation_errors())
            else:
                move.fne_blocking_text = False

    @api.depends('fne_verification_url')
    def _compute_fne_qr_img(self):
        for move in self:
            if move.fne_verification_url:
                move.fne_qr_img = Markup(
                    '<img src="/report/barcode/?barcode_type=QR&amp;value={url}&amp;width=200&amp;height=200" '
                    'alt="QR code FNE" style="width:200px;height:200px"/>'
                ).format(url=url_quote(move.fne_verification_url, safe=''))
            else:
                move.fne_qr_img = False

    def _compute_fne_mode(self):
        mode = self.env['ir.config_parameter'].sudo().get_param('fne.mode', default='test')
        for record in self:
            record.fne_mode = mode

    # ------------------------------------------------------------------
    # Config helper (évite la duplication api_key/url dans tout le module)
    # ------------------------------------------------------------------

    def _get_fne_config(self):
        """Lit, valide et retourne (api_key, mode, base_url)."""
        config = self.env['ir.config_parameter'].sudo()
        api_key = config.get_param('fne.api_key', default='').strip()
        mode = (config.get_param('fne.mode', default='test') or 'test').lower().strip()

        if not api_key:
            raise UserError(_(
                "La clé API FNE n'est pas configurée.\n\n"
                "Veuillez configurer le module FNE dans :\n"
                "Configuration > Paramètres > Section FNE"
            ))

        if mode == 'prod':
            base_url = config.get_param('fne.prod_url', default='https://www.services.fne.dgi.gouv.ci/ws')
        else:
            base_url = config.get_param('fne.test_url', default='http://54.247.95.108/ws')

        if not base_url or not base_url.strip():
            raise UserError(_(
                "L'URL de l'API FNE n'est pas configurée pour le mode '%s'.\n\n"
                "Veuillez configurer le module FNE dans :\n"
                "Configuration > Paramètres > Section FNE"
            ) % mode)

        base_url = base_url.strip()
        _logger.info("[FNE] Config chargée : mode=%s url=%s key=***%s",
                     mode, base_url, api_key[-4:] if len(api_key) > 4 else '***')
        return api_key, mode, base_url

    # ------------------------------------------------------------------
    # Détection du template client
    # ------------------------------------------------------------------

    def _detect_template(self):
        """Retourne le template FNE (B2B/B2C/B2F/B2G).

        Priorité : templateFne défini manuellement sur le partenaire,
        puis détection automatique par pays/NIF/statut gouvernemental.
        """
        partner = self.partner_id
        if partner.templateFne:
            return partner.templateFne.upper()
        if getattr(partner, 'x_is_government', False):
            return "B2G"
        if (partner.country_id and partner.country_id.code
                and partner.country_id.code != (self.company_id.country_id.code or "CI")):
            return "B2F"
        if partner.vat:
            return "B2B"
        return "B2C"

    # ------------------------------------------------------------------
    # Taxes : lecture depuis les lignes de commande
    # ------------------------------------------------------------------

    def _classify_taxes(self, line):
        """Classifie les taxes d'une ligne en codes TVA FNE et taxes personnalisées.

        Retourne (fne_taxes, custom_taxes) :
        - fne_taxes   : ex. ['TVA'] ou ['TVAB']
        - custom_taxes: ex. [{"name": "City Tax", "amount": 2.1}]

        Délègue la détection à _detect_fne_vat_code() qui gère
        les noms anglais (VAT 18%) et français (TVA), ainsi que le mapping par taux.
        """
        fne_taxes = []
        fne_vat_rate = 0.0
        custom_taxes_map = {}
        for tax in line.tax_ids:
            fne_code = _detect_fne_vat_code(tax)
            if fne_code:
                if fne_code not in fne_taxes:
                    fne_taxes.append(fne_code)
                fne_vat_rate += float(tax.amount or 0)
            else:
                key = (tax.name, tax.amount)
                custom_taxes_map[key] = {
                    "name": _truncate(tax.name, 50),
                    "amount": float(tax.amount),
                }
        # La DGI applique les customTaxes sur le TTC (HT + TVA).
        # On normalise le taux pour que DGI calcule le même montant qu'Odoo (sur HT).
        # taux_normalisé = taux / (1 + TVA%) → DGI: TTC × taux_normalisé = HT × taux
        factor = 1 + fne_vat_rate / 100
        custom_taxes = [
            {"name": ct["name"], "amount": round(ct["amount"] / factor, 4)}
            for ct in custom_taxes_map.values()
        ]
        return fne_taxes, custom_taxes

    def _compute_currency_block(self):
        if self.currency_id and self.currency_id != self.company_currency_id:
            rate = self.company_currency_id._get_conversion_rate(
                self.company_currency_id, self.currency_id, self.company_id,
                self.invoice_date or fields.Date.context_today(self),
            ) or 0.0
            return self.currency_id.name or "", float(rate)
        return "", 0.0

    # ------------------------------------------------------------------
    # Construction du payload
    # ------------------------------------------------------------------

    @staticmethod
    def _fne_line_values(line):
        """Retourne (qty, discount, montant HT unitaire) tels qu'envoyés à la FNE."""
        qty = float(line.quantity or 0)
        discount = float(line.discount or 0)
        subtotal_ht = float(line.price_subtotal or 0)  # toujours HT, même si price_include
        divisor = qty * (1 - discount / 100) if discount < 100 else 0
        amount = round(subtotal_ht / divisor, 4) if divisor else 0.0
        return qty, discount, amount

    # ------------------------------------------------------------------
    # Contrôles avant envoi (messages bloquants)
    # ------------------------------------------------------------------

    @staticmethod
    def _fne_clean_phone(raw):
        return ''.join(filter(str.isdigit, raw or ''))

    def _fne_validation_errors(self):
        """Liste des points bloquants avant certification (vide = prêt à envoyer)."""
        self.ensure_one()
        errors = []
        config = self.env['ir.config_parameter'].sudo()
        if not (config.get_param('fne.api_key') or '').strip():
            errors.append(_("La clé API FNE n'est pas configurée (Paramètres > section FNE)."))
        if not (config.get_param('fne.point_de_vente') or '').strip():
            errors.append(_("Le point de vente FNE n'est pas configuré (Paramètres > section FNE)."))
        if self.move_type not in ('out_invoice', 'out_refund'):
            return errors
        if self.state != 'posted':
            errors.append(_("La facture doit être comptabilisée (validée) avant la certification FNE."))
            return errors
        partner = self.partner_id
        if self.move_type == 'out_invoice':
            if not partner:
                errors.append(_("Le client est obligatoire."))
                return errors
            template = self._detect_template()
            if template == 'B2B':
                ncc = re.sub(r'\s', '', partner.vat or '')
                if not ncc:
                    errors.append(_("Le NCC du client est obligatoire (client professionnel B2B)."))
                elif len(ncc) != 8:
                    errors.append(_("Le NCC du client doit comporter 8 caractères (actuellement : %s).") % ncc)
            phone = self._fne_clean_phone(partner.phone)
            if not phone:
                errors.append(_("Le téléphone du client est obligatoire."))
            elif template != 'B2F' and len(phone.lstrip('0')) < 8:
                errors.append(_("Le téléphone du client semble invalide (%s) : format ivoirien attendu, 10 chiffres.") % partner.phone)
            if not (partner.email or '').strip():
                errors.append(_("L'e-mail du client est obligatoire."))
            if not self.modes_paiement:
                errors.append(_("Le mode de paiement FNE est obligatoire (champ « Méthode de paiement »)."))
            if template == 'B2F' and self.currency_id == self.company_currency_id:
                errors.append(_("Client étranger (B2F) : la facture doit être en devise étrangère."))
            if not self._get_fne_lines():
                errors.append(_("Aucune ligne à certifier (produit, quantité et prix positifs requis)."))
            for line in self._get_fne_lines():
                zero_tax = line.tax_ids.filtered(
                    lambda t: t.amount_type == 'percent' and not (t.amount or 0)
                    and not _detect_fne_vat_code(t))
                if zero_tax and not self._fne_line_tax_codes(line):
                    errors.append(_("Ligne « %(line)s » : la taxe « %(tax)s » est à 0 %% mais n'a pas de « Code FNE ». "
                                    "La FNE demande de préciser le motif de l'exonération : "
                                    "TVAD si l'exonération est prévue par la loi (ex. main d'oeuvre), "
                                    "TVAC si elle est prévue par une convention. "
                                    "Ouvrez la taxe (Comptabilité > Configuration > Taxes) et renseignez le champ « Code FNE ».")
                                  % {'line': line.name or line.product_id.display_name,
                                     'tax': ', '.join(zero_tax.mapped('name'))})
                elif not self._fne_line_tax_codes(line):
                    errors.append(_("Ligne « %s » : aucune taxe reconnue par la FNE. Si la ligne est exonérée "
                                    "(ex. main d'oeuvre), choisissez une taxe à 0 %% avec le code TVAD "
                                    "(exonération légale) ou TVAC (convention). Sinon choisissez la TVA 18 %% ou 9 %%.") % (line.name or line.product_id.display_name))
        else:
            origin = self.reversed_entry_id
            if not origin:
                errors.append(_("L'avoir doit référencer la facture d'origine."))
            elif not origin.invoice_id_from_fne:
                errors.append(_("La facture d'origine doit d'abord être certifiée FNE."))
            elif any(not l.fne_item_id for l in origin.invoice_line_ids.filtered('product_id')
                     if l.price_subtotal and l.quantity):
                errors.append(_("Certaines lignes de la facture d'origine n'ont pas d'identifiant FNE."))
        return errors

    def _fne_line_tax_codes(self, line):
        return self._classify_taxes(line)[0]

    def _get_fne_lines(self):
        """Lignes effectivement envoyées à la FNE, dans l'ordre exact du payload.

        Source unique de vérité pour _build_items() ET _apply_sign_success() :
        la DGI renvoie les items dans l'ordre d'envoi, le mapping des fne_item_id
        par index n'est correct que si les deux côtés utilisent la même liste.
        """
        lines = []
        for line in self.invoice_line_ids.filtered(lambda l: l.product_id):
            qty, _discount, amount = self._fne_line_values(line)
            if qty <= 0 or amount <= 0:
                _logger.info("[FNE] Ligne ignorée (qty=%s, amount=%s) : %s", qty, amount, line.name)
                continue
            lines.append(line)
        return lines

    def _build_items(self):
        """Construit les lignes d'articles pour le payload FNE.

        - Taxes TVA lues depuis line.tax_ids (codes TVA/TVAB/TVAC/TVAD)
        - Taxes non-TVA placées en customTaxes par ligne (GRA, AIRSI, etc.)
        """
        items = []
        for index, line in enumerate(self._get_fne_lines(), start=1):
            qty, discount, amount = self._fne_line_values(line)

            uom = _normalize_uom(line.product_uom_id.name if line.product_uom_id else "")
            fne_taxes, custom_taxes = self._classify_taxes(line)

            _logger.info("[FNE] Ligne '%s' : uom=%s taxes=%s custom=%s",
                         line.name, uom, fne_taxes, custom_taxes)

            if not fne_taxes:
                # Normalement bloqué en amont par _fne_validation_errors().
                raise UserError(_("Ligne « %s » : aucune taxe reconnue par la FNE. Choisissez la TVA 18 %% ou 9 %%, "
                                  "ou une taxe à 0 %% avec le code TVAD ou TVAC.") % (line.name or ''))

            item = {
                "reference": str(index),
                "taxes": fne_taxes,
                "customTaxes": custom_taxes,
                "description": _truncate(line.name or line.product_id.display_name or "Ligne", 255),
                "quantity": qty,
                "amount": amount,
                "measurementUnit": uom,
            }
            if discount > 0:
                item["discount"] = discount
            items.append(item)
        return items

    def _get_payment_method(self):
        odoo_method = self.modes_paiement
        if not odoo_method:
            raise UserError(_("Le mode de paiement FNE est obligatoire sur la facture %s.") % self.name)
        fne_method = PAYMENT_METHOD_MAPPING.get(odoo_method, 'check')
        _logger.info("[FNE] Payment method : %s -> %s", odoo_method, fne_method)
        return fne_method

    def _get_client_info(self):
        partner = self.partner_id
        raw_phone = partner.phone or ""
        client_phone = ''.join(filter(str.isdigit, raw_phone))
        client_email = (partner.email or "").strip()
        return {
            "clientCompanyName": _truncate(partner.name or "Client"),
            "clientPhone": client_phone,
            "clientEmail": client_email,
            "clientNcc": _truncate(partner.vat or ""),
        }

    def _fne_amount_in_words(self):
        """Total TTC en lettres (français), ex. « Cent cinq mille francs CFA ».

        Pour le franc CFA (XOF), le libellé est construit ici (« francs CFA »,
        au pluriel). Pour les autres devises on laisse Odoo (amount_to_text).
        Retourne '' si la conversion échoue : le pied de page reste alors inchangé.
        """
        self.ensure_one()
        amount = abs(self.amount_total)
        try:
            if self.currency_id.name == 'XOF':
                from num2words import num2words
                words = num2words(int(round(amount)), lang='fr').strip()
                words = words[:1].upper() + words[1:]
                return _clean_str("%s francs CFA" % words)
            words = self.currency_id.with_context(lang='fr_FR').amount_to_text(amount)
        except Exception:
            _logger.exception("[FNE] Conversion du montant en lettres impossible pour %s", self.name)
            return ''
        return _clean_str(words or '').strip()

    def _build_fne_footer(self, base_footer):
        """Pied de page envoyé à la FNE : texte du réglage + (option) montant en lettres.

        Limité à 255 caractères ; si le texte est trop long, c'est le message
        du réglage qui est raccourci, jamais le montant en lettres.
        """
        config = self.env['ir.config_parameter'].sudo()
        footer = base_footer or ''
        if config.get_param('fne.amount_in_words') in ('True', 'true', '1'):
            words = self._fne_amount_in_words()
            if words:
                phrase = "Arrêtée la présente facture à la somme de : %s" % words
                room = 255 - len(phrase) - 3
                head = footer[:room].rstrip() if room > 0 else ''
                footer = (head + " - " + phrase) if head else phrase
        return _truncate(footer, 255)

    def _prepare_base_payload(self, invoice_type):
        """Construit le payload complet pour l'API FNE.

        Seules les factures de vente (invoiceType='sale') sont certifiées.
        Les factures d'achat sont déclarées par le fournisseur de son côté.
        Taxes TVA et customTaxes portés par chaque item (doc DGI Mai 2025).
        """
        config = self.env['ir.config_parameter'].sudo()
        point_de_vente = config.get_param('fne.point_de_vente', default='').strip()
        establishment = config.get_param('fne.establishment', default='').strip()
        footer = config.get_param('fne.footer', default='Merci pour votre confiance').strip()

        if not point_de_vente:
            raise UserError(_(
                "Le point de vente n'est pas configuré pour le FNE.\n\n"
                "Veuillez le renseigner dans :\n"
                "Configuration > Paramètres > Section FNE > Point de Vente"
            ))
        if not establishment:
            establishment = self.company_id.name or "ENTREPRISE"
            _logger.warning("[FNE] Établissement non configuré, utilisation du nom de société : %s", establishment)

        items = self._build_items()
        template = self._detect_template()
        foreign_currency, foreign_rate = self._compute_currency_block()
        payment_method = self._get_payment_method()
        client_info = self._get_client_info()

        payload = {
            "invoiceType": invoice_type,
            "paymentMethod": payment_method,
            "template": template,
            "isRne": False,
            "rne": None,
            "clientCompanyName": client_info["clientCompanyName"],
            "clientPhone": client_info["clientPhone"],
            "clientEmail": client_info["clientEmail"],
            "clientNcc": client_info["clientNcc"],
            "clientSellerName": _truncate(self.invoice_user_id.name or self.env.user.name or "", 100),
            "pointOfSale": point_de_vente,
            "establishment": _truncate(establishment, 100),
            "items": items,
            "footer": self._build_fne_footer(footer),
        }
        objet = (self.fne_objet_marche or '').strip()
        if objet:
            payload["commercialMessage"] = _truncate("Objet du marché : %s" % objet, 255)
        payload["foreignCurrency"] = foreign_currency or ""
        payload["foreignCurrencyRate"] = foreign_rate if foreign_currency else 0

        _logger.info(
            "[FNE] Payload %s : type=%s method=%s template=%s client=%s amount=%s items=%d",
            self.name, invoice_type, payment_method, template,
            client_info["clientCompanyName"], self.amount_total, len(items),
        )
        return payload

    # ------------------------------------------------------------------
    # Requêtes HTTP
    # ------------------------------------------------------------------

    def _request_fne(self, method, url, headers, json_body=None, timeout=30):
        """Effectue une requête HTTP vers l'API FNE."""
        try:
            resp = requests.request(method, url, headers=headers, json=json_body, timeout=timeout)
            try:
                data = resp.json()
            except ValueError:
                data = {"raw_response": _truncate(resp.text, 200)}
            if resp.status_code in (200, 201):
                return data
            raise UserError(_("FNE %s %s : %s - %s") % (method, url, resp.status_code, data))
        except requests.Timeout as e:
            raise UserError(_(
                "Délai dépassé lors de l'appel FNE : le résultat est INCERTAIN (la DGI a peut-être "
                "certifié la facture). Vérifiez dans votre espace FNE avant de renvoyer. (%s)") % str(e))
        except requests.RequestException as e:
            raise UserError(_("Erreur réseau FNE %s %s : %s") % (method, url, str(e)))

    # ------------------------------------------------------------------
    # Application de la réponse DGI
    # ------------------------------------------------------------------

    def _apply_sign_success(self, data):
        """Applique la réponse de certification FNE sur la facture."""
        self.fne_sent = True
        self.fne_reference_dgi = data.get("reference") or False
        self.fne_verification_url = data.get("token") or False
        self.fne_warning = bool(data.get("warning"))
        self.fne_balance_sticker = int(data.get("balance_sticker") or 0)
        self.fne_datetime = self._fne_parse_datetime(data.get("invoice", {}).get("date"))
        self.invoice_id_from_fne = (
            data.get("id")
            or data.get("invoice", {}).get("id")
            or self.invoice_id_from_fne
        )
        _logger.info("[FNE] Facture %s certifiée : ref=%s id=%s",
                     self.name, self.fne_reference_dgi, self.invoice_id_from_fne)

        # Mapper les fne_item_id retournés par la DGI sur les lignes Odoo :
        # par « reference » (numéro de ligne envoyé) quand la DGI le renvoie,
        # sinon par ordre d'envoi.
        fne_items = data.get("invoice", {}).get("items", [])
        odoo_lines = self._get_fne_lines()
        ref_to_line = {str(i): l for i, l in enumerate(odoo_lines, start=1)}
        if fne_items and all(it.get("reference") in ref_to_line for it in fne_items):
            for fne_item in fne_items:
                if fne_item.get("id"):
                    ref_to_line[fne_item["reference"]].fne_item_id = fne_item["id"]
            return
        if len(fne_items) != len(odoo_lines):
            _logger.warning("[FNE] %s : %d items DGI pour %d lignes envoyées, mapping des fne_item_id incertain",
                            self.name, len(fne_items), len(odoo_lines))
        for i, fne_item in enumerate(fne_items):
            fne_item_id = fne_item.get("id")
            if not fne_item_id:
                continue
            try:
                odoo_lines[i].fne_item_id = fne_item_id
            except IndexError:
                _logger.warning("[FNE] Pas assez de lignes Odoo pour mapper l'item %d de %s", i, self.name)

    @staticmethod
    def _fne_parse_datetime(value):
        """Date ISO renvoyée par la DGI -> datetime naïf UTC (ou maintenant si absente)."""
        if value:
            try:
                return datetime.fromisoformat(value.replace('Z', '+00:00')).replace(tzinfo=None)
            except ValueError:
                pass
        return fields.Datetime.now()

    def _post_refund_to_fne(self, headers, base_url):
        """Envoie un avoir (credit note) à la DGI."""
        self.ensure_one()

        if not self.reversed_entry_id:
            raise UserError(_(
                "Le champ 'Origin' est manquant sur l'avoir %s. "
                "Impossible de trouver la facture originale."
            ) % self.name)

        origin = self.reversed_entry_id
        if origin.move_type not in ('out_invoice', 'in_invoice'):
            raise UserError(_(
                "Facture d'origine introuvable (numéro %s) pour l'avoir %s"
            ) % (self.invoice_origin, self.name))

        if not origin.invoice_id_from_fne:
            raise UserError(_(
                "ID FNE de la facture d'origine manquant pour l'avoir %s"
            ) % self.name)

        _logger.info("[FNE] REFUND %s -> origine %s (id_fne=%s)",
                     self.name, origin.name, origin.invoice_id_from_fne)

        # Appariement ligne à ligne : chaque ligne d'origine ne peut être
        # consommée qu'une seule fois. Un mapping par produit écraserait les
        # lignes en doublon (même produit facturé 2 fois à des prix différents)
        # et enverrait le même fne_item_id plusieurs fois à la DGI.
        origin_lines = list(origin.invoice_line_ids.filtered(lambda l: l.product_id and l.fne_item_id))
        used_ids = set()

        def _pick_origin_line(refund_line):
            candidates = [
                o for o in origin_lines
                if o.id not in used_ids and o.product_id == refund_line.product_id
            ]
            exact = [
                o for o in candidates
                if abs(float(o.price_unit or 0) - float(refund_line.price_unit or 0)) < 0.01
                and float(o.discount or 0) == float(refund_line.discount or 0)
            ]
            chosen = (exact or candidates or [None])[0]
            if chosen:
                used_ids.add(chosen.id)
            return chosen

        # Quantités déjà remboursées à la DGI par les avoirs précédents certifiés
        # sur la même facture (la DGI ne contrôle pas ce cumul : c'est à nous de le faire).
        already_refunded = {}
        previous_refunds = self.env['account.move'].search([
            ('reversed_entry_id', '=', origin.id),
            ('fne_sent', '=', True),
            ('state', '!=', 'cancel'),
            ('id', '!=', self.id),
        ])
        for prev_line in previous_refunds.mapped('invoice_line_ids').filtered('fne_refund_item_id'):
            already_refunded[prev_line.fne_refund_item_id] = (
                already_refunded.get(prev_line.fne_refund_item_id, 0.0) + abs(prev_line.quantity or 0)
            )

        items = []
        pairs = []  # (ligne d'avoir, ligne d'origine) pour mémoriser le ticket remboursé
        for line in self.invoice_line_ids.filtered(lambda l: l.product_id):
            qty, _discount, amount = self._fne_line_values(line)
            qty = abs(qty)
            if qty <= 0 or amount <= 0:
                _logger.info("[FNE] Avoir %s : ligne ignorée (qty=%s, amount=%s) : %s",
                             self.name, qty, amount, line.name)
                continue
            orig_line = _pick_origin_line(line)
            if not orig_line:
                raise UserError(_(
                    "ID FNE manquant pour le produit '%s' sur l'avoir %s "
                    "(aucune ligne correspondante non encore utilisée sur %s)."
                ) % (line.product_id.display_name or line.name or '', self.name, origin.name))
            invoiced_qty = abs(orig_line.quantity or 0)
            cumulated = already_refunded.get(orig_line.fne_item_id, 0.0) + qty
            if cumulated > invoiced_qty + 1e-6:
                raise UserError(_(
                    "Remboursement cumulé (%s) supérieur à la quantité facturée (%s) "
                    "pour '%s' sur %s (avoir %s). Un avoir déjà certifié couvre probablement "
                    "cet article."
                ) % (cumulated, invoiced_qty, line.product_id.display_name, origin.name, self.name))
            already_refunded[orig_line.fne_item_id] = cumulated
            items.append({"id": orig_line.fne_item_id, "quantity": float(qty)})
            pairs.append((line, orig_line))

        if not items:
            raise UserError(_("Aucune ligne valable pour le refund FNE."))

        _logger.info("[FNE] REFUND %s items=%s", self.name, items)
        endpoint = base_url.rstrip('/') + f"/external/invoices/{origin.invoice_id_from_fne}/refund"
        data = self._request_fne("POST", endpoint, headers, json_body={"items": items})

        for line, orig_line in pairs:
            line.fne_refund_item_id = orig_line.fne_item_id
        self.fne_sent = True
        self.fne_reference_dgi = data.get("reference") or False
        self.fne_verification_url = data.get("token") or False
        self.fne_warning = bool(data.get("warning"))
        self.fne_balance_sticker = int(data.get("balance_sticker") or 0)
        self.fne_datetime = fields.Datetime.now()
        _logger.info("[FNE] Avoir %s certifié : %s", self.name, data)
        return data

    # ------------------------------------------------------------------
    # Actions utilisateur
    # ------------------------------------------------------------------

    def action_send_to_fne(self):
        """Ouvre le wizard de confirmation avant la certification FNE.

        Appelé depuis le bouton "Créer FNE" (formulaire) et l'action serveur (liste).
        L'envoi réel vers l'API n'est déclenché qu'après confirmation dans le wizard.
        """
        to_send = self.filtered(
            lambda m: m.move_type in ('out_invoice', 'out_refund') and not m.fne_sent
        )
        if not to_send:
            raise UserError(_("Aucune facture éligible à la certification (déjà certifiées ou type non géré)."))

        problems = []
        for move in to_send:
            errs = move._fne_validation_errors()
            if errs:
                problems.append("%s :\n  - %s" % (move.name, "\n  - ".join(errs)))
        if problems:
            raise UserError(_("Certification FNE impossible, à corriger d'abord :\n\n%s") % "\n\n".join(problems))

        wizard = self.env['fne.confirm.wizard'].create({
            'invoice_ids': [(6, 0, to_send.ids)],
        })
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'fne.confirm.wizard',
            'res_id': wizard.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def _fne_lock(self):
        """Verrouille la facture pour la durée de la transaction (évite un double envoi)."""
        self.ensure_one()
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute(
                    "SELECT id FROM account_move WHERE id = %s FOR UPDATE NOWAIT", [self.id])
        except psycopg2.errors.LockNotAvailable:
            raise UserError(_("La facture %s est en cours de traitement par un autre utilisateur.") % self.name)

    def _execute_fne_send(self):
        """Envoie effectivement la/les factures à la DGI via l'API FNE.

        Chaque facture est traitée séparément : verrou, contrôles, envoi, puis
        validation en base immédiate. Un échec n'annule pas les factures déjà
        certifiées du même lot (évite de les renvoyer à la DGI par erreur).
        L'erreur est conservée sur la facture (champ + suivi) ; une erreur
        récapitulative est levée à la fin.
        """
        api_key, _mode, base_url = self._get_fne_config()
        headers = {
            'Authorization': f"Bearer {api_key}",
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        }
        endpoint_sign = base_url.rstrip('/') + "/external/invoices/sign"
        failures = []

        for inv in self:
            if inv.fne_sent:
                _logger.info("[FNE] %s déjà certifiée, ignorée.", inv.name)
                continue
            try:
                inv._fne_lock()
                with self.env.cr.savepoint():
                    errors = inv._fne_validation_errors()
                    if errors:
                        raise UserError("\n".join(errors))
                    if inv.move_type == 'out_invoice':
                        payload = inv._prepare_base_payload("sale")
                        if _mode == 'test':
                            # Diagnostic : contenu exact envoyé à la DGI (mode test uniquement)
                            _logger.info("[FNE] Payload JSON %s : %s", inv.name,
                                         json.dumps(payload, ensure_ascii=False))
                        data = inv._request_fne("POST", endpoint_sign, headers, json_body=payload)
                        inv._apply_sign_success(data)
                    elif inv.move_type == 'out_refund':
                        inv._post_refund_to_fne(headers, base_url)
                    else:
                        _logger.info("[FNE] %s ignorée (type %s non gérée).", inv.name, inv.move_type)
                        continue
                    inv.fne_error = False
            except UserError as e:
                msg = e.args[0] if e.args else str(e)
                failures.append((inv.name, msg))
                inv.write({'fne_error': msg})
                inv.message_post(body=_("Échec de la certification FNE : %s") % msg)
            except Exception as e:
                _logger.exception("[FNE] Exception non gérée lors de l'envoi de %s", inv.name)
                msg = str(e)
                failures.append((inv.name, msg))
                inv.write({'fne_error': msg})
            if self.env['account.move.send']._can_commit():
                self.env.cr.commit()

        if failures:
            raise UserError(_("Certification FNE non effectuée pour :\n\n%s") % "\n\n".join(
                "%s : %s" % f for f in failures))

    def action_open_fne_link(self):
        """Ouvre le lien de vérification DGI dans un nouvel onglet."""
        self.ensure_one()
        if not self.fne_verification_url:
            raise UserError(_("Aucun lien de vérification DGI n'est disponible pour cette facture."))
        return {
            'type': 'ir.actions.act_url',
            'target': 'new',
            'url': self.fne_verification_url,
        }
