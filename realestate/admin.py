import logging
import json

from django.contrib import admin
from django.contrib import messages
from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.template.response import TemplateResponse
from django.utils import timezone
from django.http import HttpResponse, HttpResponseRedirect
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from django.urls import path, reverse
from decimal import Decimal
import uuid

from openeire_api.admin import custom_admin_site
from openeire_api.business_identity import get_business_identity

from .emails import build_realestate_email_context
from .emails import get_realestate_reply_to_email
from .emails import send_templated_email
from .emails import render_templated_email_content
from .documents import build_booking_agreement_filename
from .documents import booking_agreement_missing_requirements
from .documents import generate_booking_agreement_pdf
from .models import RealEstateEnquiry
from .models import RealEstateTimelineEvent
from .models import (
    RealEstateDeliverable,
    RealEstateDelivery,
    RealEstateDeliveryAccessEvent,
    RealEstateDeliveryEmailAttempt,
    RealEstateDeliveryOverride,
    RealEstateDeliveryRecipient,
    RealEstateDeliveryUploadSession,
    RealEstateFinancialAdjustment,
    RealEstateInvoice,
    RealEstatePayment,
    RealEstateQuotationSnapshot,
)
from .delivery import (
    activate_delivery,
    build_staff_preview_url,
    revoke_recipient_access,
    rotate_recipient_secret,
)
from .delivery_emails import send_delivery_recipient_email
from .delivery_storage import get_max_size
from .finance import (
    apply_realestate_financial_adjustment,
    can_release_realestate_delivery,
    create_realestate_balance_checkout_session,
    create_custom_instalment_invoice,
    get_custom_instalment_capacity,
    ensure_invoices_for_arrangement,
    get_realestate_financial_summary,
    record_realestate_payment,
    reverse_realestate_financial_adjustment,
    revoke_delivery_override,
    void_local_realestate_invoice,
)
from .stripe_invoices import create_stripe_invoice, mark_stripe_invoice_paid_out_of_band, send_stripe_invoice
from .payment_terms import invoice_payment_label
from .payments import calculate_realestate_deposit_amounts
from .payments import prepare_realestate_deposit_checkout_session
from .package_catalogue import get_included_add_ons
from .timeline import record_timeline_event
from .financial_documents import (
    build_invoice_filename, build_receipt_filename,
    generate_invoice_pdf, generate_cash_receipt_pdf,
)


logger = logging.getLogger(__name__)


class CustomInstalmentInvoiceForm(forms.Form):
    amount = forms.DecimalField(min_value=Decimal("0.01"), decimal_places=2, max_digits=10)
    description = forms.CharField(max_length=255, label="Invoice description")
    confirmation = forms.BooleanField(
        label="I confirm this instalment amount and the whole booking total shown above."
    )


class FinancialAdjustmentForm(forms.Form):
    adjustment_type = forms.ChoiceField(
        choices=RealEstateFinancialAdjustment.AdjustmentType.choices
    )
    amount = forms.DecimalField(
        min_value=Decimal("0.01"), decimal_places=2, max_digits=10
    )
    customer_description = forms.CharField(max_length=255)
    internal_reason = forms.CharField(widget=forms.Textarea)
    confirmation = forms.BooleanField(
        label="I confirm this adjustment and the replacement invoice amount."
    )
    request_token = forms.UUIDField(widget=forms.HiddenInput)


class FinancialAdjustmentReversalForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea)
    confirmation = forms.BooleanField(
        label="I confirm this reversal and the replacement invoice amount."
    )


class RealEstateEnquiryAdminForm(forms.ModelForm):
    class Meta:
        model = RealEstateEnquiry
        fields = "__all__"

    def clean(self):
        cleaned_data = super().clean()
        package = cleaned_data.get("preferred_package")
        add_ons = set(cleaned_data.get("add_ons") or [])
        catalogue_version = (
            cleaned_data.get("catalogue_version")
            or getattr(self.instance, "catalogue_version", None)
        )
        conflicts = add_ons & get_included_add_ons(package, catalogue_version)
        instance_is_historical = bool(
            self.instance.pk
            and (
                self.instance.status in {
                    RealEstateEnquiry.Status.BOOKED,
                    RealEstateEnquiry.Status.COMPLETED,
                }
                or self.instance.booking_agreement_snapshots.exists()
            )
        )
        if conflicts and not instance_is_historical:
            labels = ", ".join(
                RealEstateEnquiry.ADD_ON_LABELS[key] for key in sorted(conflicts)
            )
            self.add_error(
                "add_ons",
                f"Already included with the selected package: {labels}.",
            )
        if cleaned_data.get("status") == RealEstateEnquiry.Status.BOOKED:
            if not cleaned_data.get("booking_agreement_received"):
                self.add_error("booking_agreement_received", "Receive the signed Booking Agreement before confirming the booking.")
            if (
                cleaned_data.get("payment_arrangement") == RealEstateEnquiry.PaymentArrangement.DEPOSIT_THEN_BALANCE
                and not self.instance.deposit_paid
            ):
                self.add_error("status", "Receive the cleared deposit before confirming the booking.")
        return cleaned_data


class RealEstateTimelineEventInline(admin.TabularInline):
    model = RealEstateTimelineEvent
    extra = 0
    can_delete = False
    readonly_fields = (
        "created_at",
        "event_type",
        "status",
        "actor_type",
        "title",
        "email_template",
        "recipient_email",
        "reference_url",
        "stripe_session_id",
        "created_by",
        "notes",
    )
    fields = readonly_fields
    ordering = ("-created_at",)
    show_change_link = True


class RealEstateQuotationSnapshotInline(admin.TabularInline):
    model = RealEstateQuotationSnapshot
    extra = 0
    can_delete = False
    fields = (
        "issued_at",
        "catalogue_version",
        "subject",
        "recipient_email",
        "created_by",
    )
    readonly_fields = fields
    ordering = ("-issued_at",)

    def has_add_permission(self, request, obj=None):
        return False


class RealEstateInvoiceInline(admin.TabularInline):
    model = RealEstateInvoice
    extra = 0
    can_delete = False
    show_change_link = True
    fields = (
        "invoice_link",
        "invoice_type",
        "status",
        "total",
        "amount_paid_inline",
        "amount_outstanding_inline",
        "stripe_status_inline",
        "stripe_links_inline",
    )
    readonly_fields = fields

    @admin.display(description="Invoice")
    def invoice_link(self, obj):
        if not obj or not obj.pk:
            return "—"
        url = reverse("customadmin:realestate_realestateinvoice_change", args=(obj.pk,))
        return format_html('<a href="{}">{}</a>', url, obj.invoice_number)

    @admin.display(description="Paid")
    def amount_paid_inline(self, obj):
        return obj.amount_paid if obj else Decimal("0.00")

    @admin.display(description="Outstanding")
    def amount_outstanding_inline(self, obj):
        return obj.amount_outstanding if obj else Decimal("0.00")

    @admin.display(description="Stripe")
    def stripe_status_inline(self, obj):
        if obj.stripe_sync_state != RealEstateInvoice.StripeSyncState.NEVER:
            return obj.get_stripe_sync_state_display()
        return obj.stripe_invoice_status or ("Checkout" if obj.stripe_checkout_url else "Not created")

    @admin.display(description="Stripe links")
    def stripe_links_inline(self, obj):
        links = []
        if obj.stripe_hosted_invoice_url:
            links.append(format_html('<a href="{}" target="_blank" rel="noopener noreferrer">Hosted</a>', obj.stripe_hosted_invoice_url))
        if obj.stripe_invoice_pdf_url:
            links.append(format_html('<a href="{}" target="_blank" rel="noopener noreferrer">PDF</a>', obj.stripe_invoice_pdf_url))
        if obj.stripe_checkout_url:
            links.append(format_html('<a href="{}" target="_blank" rel="noopener noreferrer">Checkout</a>', obj.stripe_checkout_url))
        return format_html_join(" · ", "{}", ((link,) for link in links)) if links else "—"

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class RealEstateFinancialAdjustmentInline(admin.TabularInline):
    model = RealEstateFinancialAdjustment
    extra = 0
    can_delete = False
    fields = (
        "adjustment_type",
        "amount",
        "customer_description",
        "internal_reason",
        "created_by",
        "created_at",
        "reversed_by",
        "reversed_at",
        "reversal_reason",
    )
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class RealEstateDeliveryOverrideInline(admin.TabularInline):
    model = RealEstateDeliveryOverride
    extra = 0
    can_delete = False
    show_change_link = True
    fields = (
        "state_inline",
        "reason",
        "created_by",
        "created_at",
        "revoked_by",
        "revoked_at",
        "revocation_reason",
    )
    readonly_fields = fields

    @admin.display(description="State")
    def state_inline(self, obj):
        return "Active" if obj and obj.is_active else "Revoked"

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(RealEstateEnquiry, site=custom_admin_site)
class RealEstateEnquiryAdmin(admin.ModelAdmin):
    form = RealEstateEnquiryAdminForm
    change_form_template = "admin/realestate/enquiry/change_form.html"
    EMAIL_TIMELINE_EVENTS = {
        "quote": (
            RealEstateTimelineEvent.EventType.QUOTE_SENT,
            "Quote email sent",
            "",
        ),
        "booking_agreement": (
            RealEstateTimelineEvent.EventType.BOOKING_AGREEMENT_SENT,
            "Booking agreement email sent",
            "booking_agreement_link",
        ),
        "deposit_request": (
            RealEstateTimelineEvent.EventType.DEPOSIT_REQUEST_SENT,
            "Deposit request email sent",
            "deposit_payment_link",
        ),
        "confirmation": (
            RealEstateTimelineEvent.EventType.CONFIRMATION_SENT,
            "Confirmation email sent",
            "",
        ),
        "invoice_issued": (
            RealEstateTimelineEvent.EventType.INVOICE_ISSUED,
            "Invoice email sent",
            "",
        ),
        "payment_reminder": (
            RealEstateTimelineEvent.EventType.NOTE,
            "Payment reminder email sent",
            "",
        ),
        "cash_receipt": (
            RealEstateTimelineEvent.EventType.PAYMENT_RECORDED,
            "Cash receipt email sent",
            "",
        ),
        "payment_received": (
            RealEstateTimelineEvent.EventType.PAYMENT_RECORDED,
            "Payment received email sent",
            "",
        ),
        "overdue_payment": (
            RealEstateTimelineEvent.EventType.NOTE,
            "Overdue payment email sent",
            "",
        ),
        "weather_reschedule": (
            RealEstateTimelineEvent.EventType.WEATHER_RESCHEDULE_SENT,
            "Weather reschedule email sent",
            "",
        ),
        "delivery": (
            RealEstateTimelineEvent.EventType.DELIVERY_SENT,
            "Delivery email sent",
            "delivery_link",
        ),
        "follow_up": (
            RealEstateTimelineEvent.EventType.FOLLOW_UP_SENT,
            "Follow-up email sent",
            "review_link",
        ),
        "thank_you": (
            RealEstateTimelineEvent.EventType.THANK_YOU_SENT,
            "Thank-you email sent",
            "review_link",
        ),
    }

    booking_field_help_texts = {
        "booking_agreement_link": (
            "Optional future e-signature/external signing URL. The Booking "
            "Agreement PDF is attached automatically when sending the Booking "
            "Agreement email."
        ),
        "delivery_provider": (
            "Where the finished media package is hosted. Until the OpenEire "
            "Client Portal is available, MyAirBridge is the recommended provider."
        ),
        "delivery_link": (
            'Secure download URL used for the "Download Files" button in the '
            "Delivery email."
        ),
        "review_link": (
            "Review URL shown as the Follow-up/Thank-you email CTA, usually "
            "the Google review link."
        ),
    }
    list_display = (
        "created_at",
        "name",
        "company_name",
        "county",
        "preferred_package",
        "preferred_date",
        "status",
        "form_schema_version",
        "quoted_price",
        "print_source",
        "shoot_date",
        "booking_agreement_received",
        "deposit_paid",
        "internal_notification_sent_at",
        "client_confirmation_sent_at",
    )
    list_filter = (
        "status",
        "preferred_package",
        "catalogue_version",
        "county",
        "client_type",
        "how_heard",
        "print_source",
        "created_at",
        "form_schema_version",
    )
    search_fields = (
        "name",
        "email",
        "phone",
        "company_name",
        "property_address",
        "eircode",
    )
    readonly_fields = (
        "print_source",
        "created_at",
        "updated_at",
        "form_schema_version",
        "stripe_deposit_session_id",
        "deposit_paid_at",
        "deposit_paid",
        "pricing_snapshot_version",
        "price_input_is_gross",
        "vat_registered_at_quote",
        "quoted_vat_rate",
        "quoted_subtotal",
        "quoted_vat_amount",
        "quoted_total",
        "quoted_deposit_amount",
        "quoted_balance_due",
        "financial_summary",
        "internal_notification_sent_at",
        "client_confirmation_sent_at",
        "enquiry_email_last_attempt_at",
        "enquiry_email_last_error",
    )
    actions = (
        "send_quote_email",
        "send_booking_agreement_email",
        "send_deposit_request_email",
        "issue_arrangement_invoices",
        "create_balance_checkout",
        "send_confirmation_email",
        "send_delivery_email",
        "send_follow_up_email",
        "send_weather_reschedule_email",
        "send_thank_you_email",
    )
    inlines = (
        RealEstateQuotationSnapshotInline,
        RealEstateFinancialAdjustmentInline,
        RealEstateInvoiceInline,
        RealEstateDeliveryOverrideInline,
        RealEstateTimelineEventInline,
    )
    fieldsets = (
        (
            "Contact",
            {
                "fields": (
                    "name",
                    "email",
                    "phone",
                    "company_name",
                    "client_type",
                    "how_heard",
                    "print_source",
                    "consent_to_contact",
                    "form_schema_version",
                )
            },
        ),
        (
            "Property",
            {
                "fields": (
                    "property_address",
                    "county",
                    "eircode",
                    "no_eircode",
                    "location_details",
                    "access_contact",
                    "access_notes",
                )
            },
        ),
        (
            "Property scope",
            {
                "fields": (
                    "property_type",
                    "property_type_details",
                    "bedroom_count",
                    "floor_count",
                    "secondary_accommodation",
                    "secondary_accommodation_details",
                    "outbuildings",
                    "outbuildings_details",
                    "grounds_size",
                    "internal_floor_area",
                    "internal_floor_area_unit",
                    "property_features",
                )
            },
        ),
        (
            "Access & readiness",
            {
                "fields": (
                    "occupancy_status",
                    "access_provider",
                    "access_contact_name",
                    "access_contact_phone",
                    "readiness_acknowledged",
                )
            },
        ),
        (
            "Package & Add-ons",
            {
                "fields": (
                    "catalogue_version",
                    "preferred_package",
                    "agreed_scope",
                    "agreed_photograph_count",
                    "add_ons",
                    "custom_review_reasons",
                    "custom_review_notes",
                    "additional_stills_quantity",
                    "travel_supplement_amount",
                    "travel_details",
                    "scheduling_preference",
                    "preferred_date",
                    "alternative_date",
                    "preferred_time_window",
                    "on_camera",
                    "on_camera_people",
                    "audio_requirements",
                    "message",
                )
            },
        ),
        (
            "Pipeline",
            {
                "fields": (
                    "status",
                    "quoted_price",
                    "shoot_date",
                    "shoot_time",
                )
            },
        ),
        (
            "Enquiry email delivery",
            {
                "fields": (
                    "internal_notification_sent_at",
                    "client_confirmation_sent_at",
                    "enquiry_email_last_attempt_at",
                    "enquiry_email_last_error",
                ),
            },
        ),
        (
            "Financial workflow",
            {
                "fields": (
                    "payment_arrangement", "payment_due_date", "expected_payment_method",
                    "custom_payment_terms", "custom_required_total", "financial_summary",
                ),
                "description": "Choose the arrangement before issuing invoices. It is locked afterwards.",
            },
        ),
        (
            "Booking & Delivery Links",
            {
                "fields": (
                    "proposed_shoot_date",
                    "booking_agreement_received",
                    "delivery_provider",
                    "delivery_link",
                    "review_link",
                    "booking_agreement_link",
                )
            },
        ),
        (
            "Compatibility payment fields",
            {
                "classes": ("collapse",),
                "fields": (
                    "deposit_payment_link",
                    "stripe_deposit_session_id",
                    "deposit_paid",
                    "deposit_paid_at",
                )
            },
        ),
        (
            "Pricing snapshot",
            {
                "classes": ("collapse",),
                "fields": (
                    "pricing_snapshot_version",
                    "price_input_is_gross",
                    "vat_registered_at_quote",
                    "quoted_vat_rate",
                    "quoted_subtotal",
                    "quoted_vat_amount",
                    "quoted_total",
                    "quoted_deposit_amount",
                    "quoted_balance_due",
                ),
                "description": (
                    "Immutable monetary values used for quote documents, deposits, "
                    "balances, and Stripe validation. Existing quotes retain their "
                    "original VAT treatment."
                ),
            },
        ),
        (
            "Notes",
            {
                "fields": ("internal_notes",)
            },
        ),
        (
            "Timestamps",
            {
                "classes": ("collapse",),
                "fields": (
                    "created_at",
                    "updated_at",
                )
            },
        ),
    )

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj and obj.invoices.exists():
            return (*fields, "payment_arrangement", "custom_required_total", "custom_payment_terms")
        return fields

    def _isoformat_date(self, value):
        return value.isoformat() if value else ""

    @admin.display(description="Financial summary")
    def financial_summary(self, enquiry):
        if not enquiry or not enquiry.pk:
            return "Save the enquiry to create financial records."
        invoices = list(enquiry.invoices.all())
        summary = get_realestate_financial_summary(enquiry)
        rows = []
        for invoice in invoices:
            url = reverse("customadmin:realestate_realestateinvoice_change", args=(invoice.pk,))
            stripe_link = (
                format_html(' <a href="{}" target="_blank" rel="noopener noreferrer">Stripe invoice</a>', invoice.stripe_hosted_invoice_url)
                if invoice.stripe_hosted_invoice_url else ""
            )
            rows.append(
                format_html(
                    '<li><a href="{}">{}</a>: EUR {}; paid EUR {}; outstanding EUR {}; Stripe {}{}</li>',
                    url, invoice.invoice_number, invoice.total, invoice.amount_paid,
                    invoice.amount_outstanding,
                    invoice.get_stripe_sync_state_display() if invoice.stripe_sync_state != RealEstateInvoice.StripeSyncState.NEVER else invoice.stripe_invoice_status or "not created",
                    stripe_link,
                )
            )
        guidance = {
            RealEstateEnquiry.PaymentArrangement.DEPOSIT_THEN_BALANCE: "Deposit and balance invoices; deposit is required before confirmation.",
            RealEstateEnquiry.PaymentArrangement.FULL_UPFRONT: "One full invoice; payment is required before confirmation.",
            RealEstateEnquiry.PaymentArrangement.FULL_ON_SHOOT_DAY: "One full invoice due on the shoot day; booking may be confirmed while unpaid.",
            RealEstateEnquiry.PaymentArrangement.CUSTOM: "Explicit custom terms and invoice amounts are required.",
        }.get(enquiry.payment_arrangement, "")
        return format_html(
            '<div style="padding:12px;border:1px solid #ccc"><strong>Original total:</strong> EUR {} &nbsp; '
            '<strong>Adjustments:</strong> - EUR {} &nbsp; <strong>Adjusted total:</strong> EUR {}<br>'
            '<strong>Paid:</strong> EUR {} &nbsp; <strong>Balance due:</strong> EUR {} &nbsp; '
            '<strong>Outstanding:</strong> EUR {}<br>'
            '<strong>Agreement:</strong> {} &nbsp; <strong>Booking:</strong> {} &nbsp; '
            '<strong>Delivery:</strong> {} &nbsp; <strong>Override:</strong> {}<br>'
            '<strong>Workflow:</strong> {}<ul>{}</ul></div>',
            summary.original_required_total,
            summary.total_active_adjustments,
            summary.adjusted_required_total,
            summary.total_cleared_payments,
            summary.adjusted_balance_due,
            summary.adjusted_balance_due,
            "Received" if enquiry.booking_agreement_received else "Pending",
            enquiry.get_status_display(),
            "Ready" if can_release_realestate_delivery(enquiry) else "Locked",
            "Active" if enquiry.delivery_overrides.filter(revoked_at__isnull=True).exists() else "None",
            guidance, format_html_join("", "{}", ((row,) for row in rows)),
        )

    def _money(self, value):
        return f"€{Decimal(value or 0):.2f}"

    def _admin_change_url(self, model_name, obj):
        return reverse(f"customadmin:realestate_{model_name}_change", args=(obj.pk,))

    def _ops_url(self, enquiry, action, invoice=None, payment=None, override=None):
        url = reverse(
            "customadmin:realestate_realestateenquiry_ops_action",
            args=(enquiry.pk, action),
        )
        query = []
        if invoice:
            query.append(f"invoice={invoice.pk}")
        if payment:
            query.append(f"payment={payment.pk}")
        if override:
            query.append(f"override={override.pk}")
        return f"{url}?{'&'.join(query)}" if query else url

    def _nonvoid_invoices(self, enquiry):
        return list(
            enquiry.invoices.exclude(status=RealEstateInvoice.Status.VOID)
            .prefetch_related("payments")
            .order_by("created_at")
        )

    def _invoice_for_next_payment(self, invoices):
        priority = {
            RealEstateInvoice.InvoiceType.DEPOSIT: 1,
            RealEstateInvoice.InvoiceType.FULL: 2,
            RealEstateInvoice.InvoiceType.BALANCE: 3,
            RealEstateInvoice.InvoiceType.ADJUSTMENT: 4,
        }
        outstanding = [invoice for invoice in invoices if invoice.amount_outstanding > 0]
        return sorted(outstanding, key=lambda invoice: priority.get(invoice.invoice_type, 99))[0] if outstanding else None

    def _stripe_invoice_candidate(self, invoices):
        return self._invoice_for_next_payment(invoices) or next(
            (
                invoice
                for invoice in invoices
                if invoice.stripe_invoice_id and not invoice.stripe_marked_paid_out_of_band_at
            ),
            None,
        ) or (invoices[0] if invoices else None)

    def _delivery_lock_reason(self, enquiry, invoices, ready):
        if ready:
            return "Payment complete or active override"
        if not invoices:
            return "required invoice has not been issued"
        unpaid = [invoice.invoice_number for invoice in invoices if invoice.amount_outstanding > 0]
        if unpaid:
            return "full payment required"
        return "required final invoice missing"

    def _recommended_next_step(self, enquiry, invoices, payment_invoice, ready, active_override):
        if (enquiry.payment_arrangement == RealEstateEnquiry.PaymentArrangement.CUSTOM
                and not payment_invoice and enquiry.adjusted_balance_due > 0):
            return "Create custom instalment invoice", "create-custom-instalment"
        if not invoices:
            if enquiry.payment_arrangement == RealEstateEnquiry.PaymentArrangement.DEPOSIT_THEN_BALANCE:
                return "Send deposit invoice", "send-deposit-request"
            return "Issue invoice", "issue-invoices"
        if payment_invoice:
            if (
                enquiry.payment_arrangement == RealEstateEnquiry.PaymentArrangement.FULL_ON_SHOOT_DAY
                and enquiry.expected_payment_method == RealEstateEnquiry.ExpectedPaymentMethod.CASH
            ):
                return "Record full cash payment", "record-cash-payment"
            if enquiry.expected_payment_method == RealEstateEnquiry.ExpectedPaymentMethod.BANK_TRANSFER:
                return "Record bank transfer", "record-bank-payment"
            return "Open/send Stripe invoice", "create-send-stripe-invoice"
        local_paid_stripe_open = next(
            (
                invoice for invoice in invoices
                if invoice.amount_outstanding == 0
                and invoice.stripe_invoice_id
                and not invoice.stripe_marked_paid_out_of_band_at
                and invoice.stripe_invoice_status not in {"paid", "void"}
            ),
            None,
        )
        if local_paid_stripe_open:
            return "Mark Stripe invoice paid out of band", "mark-stripe-paid-out-of-band"
        if ready and not enquiry.delivery_link:
            return "Add delivery link", "edit-delivery-link"
        if ready and enquiry.delivery_link:
            return "Send delivery email", "send-delivery-email"
        if active_override:
            return "Review delivery override", "view-timeline"
        return "Review financial records", "view-invoices"

    def _build_operations_hub(self, request, enquiry):
        if not enquiry or not enquiry.pk:
            return None

        invoices = self._nonvoid_invoices(enquiry)
        payments = list(
            RealEstatePayment.objects.filter(invoice__enquiry=enquiry)
            .select_related("invoice", "recorded_by")
            .order_by("-paid_at", "-created_at")
        )
        adjustments = list(
            enquiry.financial_adjustments.select_related("created_by", "reversed_by")
            .order_by("-created_at")
        )
        active_override = enquiry.delivery_overrides.filter(revoked_at__isnull=True).first()
        ready = can_release_realestate_delivery(enquiry)
        summary = get_realestate_financial_summary(enquiry)
        deposit_invoice = next((invoice for invoice in invoices if invoice.invoice_type == RealEstateInvoice.InvoiceType.DEPOSIT), None)
        balance_invoice = next((invoice for invoice in invoices if invoice.invoice_type == RealEstateInvoice.InvoiceType.BALANCE), None)
        payment_invoice = self._invoice_for_next_payment(invoices)
        stripe_invoice = self._stripe_invoice_candidate(invoices)
        latest_cash_receipt = next((payment for payment in payments if payment.cash_receipt_number), None)
        recommended_label, recommended_action = self._recommended_next_step(
            enquiry, invoices, payment_invoice, ready, active_override
        )

        can_change = self.has_change_permission(request, enquiry)
        can_view_invoice = request.user.has_perm("realestate.view_realestateinvoice")
        can_view_payment = request.user.has_perm("realestate.view_realestatepayment")
        can_view_timeline = request.user.has_perm("realestate.view_realestatetimelineevent")
        can_apply_adjustment = request.user.has_perm(
            "realestate.apply_financial_adjustment"
        )
        can_reverse_adjustment = request.user.has_perm(
            "realestate.reverse_financial_adjustment"
        )

        buttons = []

        def add_button(label, action=None, *, href=None, style="secondary", enabled=True, method="GET", invoice=None, payment=None, override=None):
            if not enabled:
                return
            buttons.append({
                "label": label,
                "href": href or self._ops_url(enquiry, action, invoice=invoice, payment=payment, override=override),
                "style": style,
                "method": method,
            })

        add_button(
            "Issue invoice",
            "issue-invoices",
            style="primary" if recommended_action == "issue-invoices" else "secondary",
            enabled=can_change and not invoices and enquiry.payment_arrangement != RealEstateEnquiry.PaymentArrangement.CUSTOM,
        )
        add_button(
            "Create custom instalment invoice",
            "create-custom-instalment",
            style="primary" if recommended_action == "create-custom-instalment" else "secondary",
            enabled=can_change and request.user.has_perm("realestate.add_realestateinvoice")
            and enquiry.payment_arrangement == RealEstateEnquiry.PaymentArrangement.CUSTOM,
        )
        add_button(
            "Apply financial adjustment",
            "apply-financial-adjustment",
            enabled=can_change and can_apply_adjustment,
        )
        add_button(
            "Send deposit invoice",
            "send-deposit-request",
            style="primary" if recommended_action == "send-deposit-request" else "secondary",
            enabled=can_change and enquiry.payment_arrangement == RealEstateEnquiry.PaymentArrangement.DEPOSIT_THEN_BALANCE and not enquiry.deposit_paid,
        )
        add_button(
            "Create/send Stripe invoice",
            "create-send-stripe-invoice",
            invoice=stripe_invoice,
            style="primary" if recommended_action == "create-send-stripe-invoice" else "secondary",
            enabled=can_change and bool(stripe_invoice) and stripe_invoice.amount_outstanding > 0,
        )
        add_button(
            "Open Stripe hosted invoice",
            href=stripe_invoice.stripe_hosted_invoice_url if stripe_invoice else "",
            enabled=bool(stripe_invoice and stripe_invoice.stripe_hosted_invoice_url),
        )
        add_button(
            "Download Stripe PDF",
            href=stripe_invoice.stripe_invoice_pdf_url if stripe_invoice else "",
            enabled=bool(stripe_invoice and stripe_invoice.stripe_invoice_pdf_url),
        )
        add_button("Download local invoice PDF", "download-local-invoice", invoice=stripe_invoice, enabled=bool(stripe_invoice))
        add_button(
            "Record cash payment",
            "record-cash-payment",
            invoice=payment_invoice,
            style="primary" if recommended_action == "record-cash-payment" else "secondary",
            enabled=can_change and bool(payment_invoice),
        )
        add_button(
            "Record bank transfer",
            "record-bank-payment",
            invoice=payment_invoice,
            style="primary" if recommended_action == "record-bank-payment" else "secondary",
            enabled=can_change and bool(payment_invoice),
        )
        add_button("Download cash receipt", "download-cash-receipt", payment=latest_cash_receipt, enabled=bool(latest_cash_receipt))
        add_button("Email cash receipt", "send-cash-receipt-email", payment=latest_cash_receipt, enabled=can_change and bool(latest_cash_receipt))
        add_button("Email invoice issued", "send-invoice-issued-email", invoice=stripe_invoice, enabled=can_change and bool(stripe_invoice))
        add_button("Email payment reminder", "send-payment-reminder-email", invoice=stripe_invoice, enabled=can_change and bool(stripe_invoice and stripe_invoice.amount_outstanding > 0))
        add_button("Email payment received", "send-payment-received-email", invoice=stripe_invoice, enabled=can_change and bool(stripe_invoice and stripe_invoice.amount_outstanding == 0))
        add_button("Email overdue payment", "send-overdue-payment-email", invoice=stripe_invoice, enabled=can_change and bool(stripe_invoice and stripe_invoice.amount_outstanding > 0))
        add_button(
            "Mark Stripe invoice paid out of band",
            "mark-stripe-paid-out-of-band",
            invoice=stripe_invoice,
            style="primary" if recommended_action == "mark-stripe-paid-out-of-band" else "secondary",
            enabled=can_change and bool(stripe_invoice and stripe_invoice.stripe_invoice_id and stripe_invoice.amount_outstanding == 0 and not stripe_invoice.stripe_marked_paid_out_of_band_at),
        )
        add_button("Send payment reminder", "send-stripe-reminder", invoice=stripe_invoice, enabled=can_change and bool(stripe_invoice and stripe_invoice.stripe_invoice_id and stripe_invoice.amount_outstanding > 0))
        portal_delivery = getattr(enquiry, "portal_delivery", None)
        add_button(
            "Open portal delivery" if portal_delivery else "Create portal delivery",
            href=(
                reverse(
                    "customadmin:realestate_realestatedelivery_change",
                    args=(portal_delivery.pk,),
                )
                if portal_delivery
                else reverse("customadmin:realestate_realestatedelivery_add")
                + f"?enquiry={enquiry.pk}"
            ),
            enabled=can_change,
        )
        add_button("Add/edit MyAirBridge link", href="#id_delivery_link", style="primary" if recommended_action == "edit-delivery-link" else "secondary", enabled=can_change)
        add_button("Send confirmation email", "send-confirmation-email", enabled=can_change)
        add_button("Send delivery email", "send-delivery-email", style="primary" if recommended_action == "send-delivery-email" else "secondary", enabled=can_change and ready and bool(enquiry.delivery_link))
        add_button("Grant delivery override", "grant-delivery-override", style="danger", enabled=can_change and not ready and not active_override)
        add_button("Revoke delivery override", "revoke-delivery-override", override=active_override, style="danger", enabled=can_change and bool(active_override))
        add_button("View all related invoices", href=reverse("customadmin:realestate_realestateinvoice_changelist") + f"?enquiry__id__exact={enquiry.pk}", enabled=can_view_invoice)
        add_button("View all related payments", href=reverse("customadmin:realestate_realestatepayment_changelist") + f"?invoice__enquiry__id__exact={enquiry.pk}", enabled=can_view_payment)
        add_button("View timeline", href=reverse("customadmin:realestate_realestatetimelineevent_changelist") + f"?enquiry__id__exact={enquiry.pk}", enabled=can_view_timeline)

        invoice_rows = []
        for invoice in invoices:
            invoice_rows.append({
                "number": invoice.invoice_number,
                "url": self._admin_change_url("realestateinvoice", invoice),
                "type": invoice.get_invoice_type_display(),
                "status": invoice.get_status_display(),
                "total": self._money(invoice.total),
                "paid": self._money(invoice.amount_paid),
                "outstanding": self._money(invoice.amount_outstanding),
                "stripe_status": (
                    invoice.get_stripe_sync_state_display()
                    if invoice.stripe_sync_state != RealEstateInvoice.StripeSyncState.NEVER
                    else invoice.stripe_invoice_status or ("Checkout" if invoice.stripe_checkout_url else "Not created")
                ),
                "hosted_url": invoice.stripe_hosted_invoice_url,
                "pdf_url": invoice.stripe_invoice_pdf_url,
            })

        payment_rows = []
        for payment in payments:
            payment_rows.append({
                "invoice_number": payment.invoice.invoice_number,
                "invoice_url": self._admin_change_url("realestateinvoice", payment.invoice),
                "method": payment.get_method_display(),
                "status": payment.get_status_display(),
                "amount": self._money(payment.amount),
                "paid_at": payment.paid_at,
                "receipt_number": payment.cash_receipt_number or "—",
                "reference": payment.external_reference or payment.bank_lodgement_reference or "—",
            })

        override_rows = []
        for override in enquiry.delivery_overrides.select_related("created_by", "revoked_by").order_by("-created_at"):
            override_rows.append({
                "state": "Active" if override.is_active else "Revoked",
                "reason": override.reason,
                "created_by": override.created_by,
                "created_at": override.created_at,
                "revoked_at": override.revoked_at,
            })

        adjustment_rows = []
        for adjustment in adjustments:
            adjustment_rows.append({
                "type": adjustment.get_adjustment_type_display(),
                "amount": self._money(adjustment.amount),
                "customer_description": adjustment.customer_description,
                "created_by": adjustment.created_by,
                "created_at": adjustment.created_at,
                "state": "Active" if adjustment.is_active else "Reversed",
                "reversal_reason": adjustment.reversal_reason,
                "reverse_url": (
                    self._ops_url(enquiry, "reverse-financial-adjustment")
                    + f"?adjustment={adjustment.pk}"
                    if adjustment.is_active and can_reverse_adjustment
                    else ""
                ),
            })

        return {
            "booking": {
                "status": enquiry.get_status_display(),
                "shoot": enquiry.shoot_date or enquiry.preferred_date or "To be confirmed",
                "package": enquiry.get_preferred_package_summary(),
                "turnaround": enquiry.get_preferred_package_turnaround_label(),
                "arrangement": enquiry.get_payment_arrangement_display(),
                "expected_method": enquiry.get_expected_payment_method_display() or "Not set",
                "agreement": "Received" if enquiry.booking_agreement_received else "Pending",
            },
            "financial": {
                "original_total": self._money(summary.original_required_total),
                "adjustments": self._money(summary.total_active_adjustments),
                "adjusted_total": self._money(summary.adjusted_required_total),
                "deposit_required": self._money(deposit_invoice.total if deposit_invoice else getattr(enquiry, "quoted_deposit_amount", None)) if enquiry.payment_arrangement == RealEstateEnquiry.PaymentArrangement.DEPOSIT_THEN_BALANCE else "Not applicable",
                "deposit_paid": "Yes" if enquiry.deposit_paid else "No",
                "balance_due": self._money(summary.adjusted_balance_due),
                "paid": self._money(summary.total_cleared_payments),
                "outstanding": self._money(summary.adjusted_balance_due),
                "invoice_numbers": ", ".join(invoice.invoice_number for invoice in invoices) or "None",
                "stripe_status": stripe_invoice.stripe_invoice_status if stripe_invoice and stripe_invoice.stripe_invoice_status else ("Open" if stripe_invoice and stripe_invoice.stripe_invoice_id else "Not created"),
                "payment_status": "Paid" if summary.adjusted_balance_due == 0 and invoices else ("Part paid" if summary.total_cleared_payments else "Unpaid"),
            },
            "delivery": {
                "state": "Ready" if ready and not enquiry.delivery_link else ("Released" if ready and enquiry.delivery_link else "Locked"),
                "reason": self._delivery_lock_reason(enquiry, invoices, ready),
                "provider": enquiry.get_delivery_provider_display(),
                "link_status": "Stored" if enquiry.delivery_link else "Missing",
                "override": "Active" if active_override else "None",
            },
            "recommended": {"label": recommended_label, "action": recommended_action},
            "buttons": buttons,
            "invoices": invoice_rows,
            "payments": payment_rows,
            "adjustments": adjustment_rows,
            "overrides": override_rows,
        }

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "<path:object_id>/ops/<slug:action>/",
                self.admin_site.admin_view(self.operations_action_view),
                name="realestate_realestateenquiry_ops_action",
            ),
        ]
        return custom_urls + urls

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        extra_context = extra_context or {}
        if object_id:
            enquiry = self.get_object(request, object_id)
            if enquiry:
                from .authorisation_views import hub_context
                extra_context["property_authorisation_hub"] = hub_context(enquiry)
                extra_context["operations_hub"] = self._build_operations_hub(request, enquiry)
        return super().changeform_view(request, object_id, form_url, extra_context)

    def _require_change_permission(self, request, enquiry):
        if not self.has_change_permission(request, enquiry):
            raise PermissionDenied("You do not have permission to change this enquiry.")

    def _get_ops_invoice(self, enquiry, request):
        invoice_id = request.GET.get("invoice") or request.POST.get("invoice")
        if invoice_id:
            return enquiry.invoices.exclude(
                status=RealEstateInvoice.Status.VOID,
            ).get(pk=invoice_id)
        invoices = self._nonvoid_invoices(enquiry)
        return self._stripe_invoice_candidate(invoices)

    def _confirm_action(
        self, request, enquiry, *, action, title, message, invoice=None,
        danger=False, template_base="", recipient="", amount="", due_date="",
    ):
        return TemplateResponse(request, "admin/realestate/confirm_action.html", {
            **self.admin_site.each_context(request),
            "title": title,
            "message": message,
            "enquiry": enquiry,
            "action": action,
            "invoice": invoice,
            "danger": danger,
            "template_base": template_base,
            "arrangement": enquiry.get_payment_arrangement_display(),
            "recipient": recipient,
            "amount": amount,
            "due_date": due_date,
        })

    def _redirect_to_enquiry(self, enquiry):
        return HttpResponseRedirect(
            reverse("customadmin:realestate_realestateenquiry_change", args=(enquiry.pk,))
        )

    def _record_ops_payment(self, request, enquiry, *, method):
        self._require_change_permission(request, enquiry)
        invoice = self._get_ops_invoice(enquiry, request)
        if not invoice or invoice.amount_outstanding <= 0:
            raise ValidationError("No outstanding invoice is available for payment.")
        initial = {
            "amount": invoice.amount_outstanding,
            "method": method,
            "received_at": timezone.now(),
        }
        form = ManualPaymentForm(
            request.POST if request.method == "POST" else None,
            initial=initial,
        )
        if request.method == "POST" and form.is_valid():
            payment, _ = record_realestate_payment(
                invoice=invoice,
                amount=form.cleaned_data["amount"],
                method=method,
                paid_at=form.cleaned_data["received_at"],
                recorded_by=request.user,
                external_reference=form.cleaned_data["payer_reference"],
                bank_lodgement_reference=form.cleaned_data["bank_lodgement_reference"],
                notes=form.cleaned_data["notes"],
            )
            self.message_user(request, f"Payment recorded for {invoice.invoice_number}.", level=messages.SUCCESS)
            return self._redirect_to_enquiry(enquiry)
        return TemplateResponse(request, "admin/realestate/manual_payment.html", {
            **self.admin_site.each_context(request),
            "form": form,
            "invoice": invoice,
            "title": f"Record {RealEstatePayment.Method(method).label.lower()} for {invoice.invoice_number}",
            "return_url": reverse("customadmin:realestate_realestateenquiry_change", args=(enquiry.pk,)),
        })

    def _confirmation_blocker(self, enquiry):
        if not enquiry.booking_agreement_received:
            return "Bookings cannot be confirmed until the signed Booking Agreement is received."
        if enquiry.payment_arrangement == RealEstateEnquiry.PaymentArrangement.FULL_UPFRONT:
            full_invoice = enquiry.invoices.filter(
                invoice_type=RealEstateInvoice.InvoiceType.FULL,
                status=RealEstateInvoice.Status.PAID,
            ).first()
            if not full_invoice:
                return "Full-upfront bookings cannot be confirmed until the full invoice is paid."
        if enquiry.payment_arrangement == RealEstateEnquiry.PaymentArrangement.DEPOSIT_THEN_BALANCE:
            if not enquiry.deposit_paid:
                return "Deposit bookings cannot be confirmed until the deposit is paid."
        return ""

    def _send_single_realestate_email(
        self, request, enquiry, *, template_base, subject, description, invoice=None,
        payment=None,
    ):
        email = str(getattr(enquiry, "email", "") or "").strip()
        if not email:
            raise ValidationError("No client email is available.")
        context = self._build_base_context(enquiry)
        context.update(build_realestate_email_context(enquiry))
        if invoice:
            context.update({
                "invoice_payment_label": invoice_payment_label(enquiry, invoice),
                "invoice_number": invoice.invoice_number,
                "invoice_type": invoice.get_invoice_type_display(),
                "stripe_hosted_invoice_url": invoice.stripe_hosted_invoice_url,
                "outstanding_amount": invoice.amount_outstanding,
            })
        if payment:
            context.update({
                "cash_receipt_number": payment.cash_receipt_number,
                "payment_amount": payment.amount,
                "payment_received_at": payment.paid_at,
            })
        if invoice or payment:
            context = build_realestate_email_context(enquiry, **context)
        try:
            send_templated_email(
                subject=subject,
                to=[email],
                template_base=template_base,
                context=context,
                reply_to=self._get_reply_to(),
            )
        except Exception as exc:
            self._record_email_timeline_event(
                enquiry,
                request,
                template_base=template_base,
                email=email,
                context=context,
                status=RealEstateTimelineEvent.EventStatus.FAILED,
                notes=f"{exc.__class__.__name__}: {exc}",
            )
            raise
        self._record_email_timeline_event(
            enquiry,
            request,
            template_base=template_base,
            email=email,
            context=context,
            status=RealEstateTimelineEvent.EventStatus.SENT,
        )
        self.message_user(request, f"{description} sent.", level=messages.SUCCESS)

    def _confirm_email_action(self, request, enquiry, *, action, title, template_base, invoice=None):
        context = build_realestate_email_context(enquiry)
        amount = context.get("outstanding_amount") or context.get("total_required")
        due_date = context.get("payment_due_date")
        if invoice:
            amount = self._money(invoice.amount_outstanding)
            if invoice.due_at:
                due_date = self._date_key(invoice.due_at.date())
        return self._confirm_action(
            request,
            enquiry,
            action=action,
            invoice=invoice,
            title=title,
            message="Confirm before sending this customer email.",
            template_base=template_base,
            recipient=enquiry.email,
            amount=amount,
            due_date=due_date,
        )

    def operations_action_view(self, request, object_id, action):
        if action.startswith("authorisation-"):
            from django.shortcuts import get_object_or_404
            from .authorisation_views import staff_authorisation
            enquiry = get_object_or_404(RealEstateEnquiry, pk=object_id)
            return staff_authorisation(request, self, enquiry, action)
        enquiry = self.get_object(request, object_id)
        if not enquiry:
            raise RealEstateEnquiry.DoesNotExist()

        try:
            self._require_change_permission(request, enquiry)

            if action == "create-custom-instalment":
                if not request.user.has_perm("realestate.add_realestateinvoice"):
                    raise PermissionDenied("Invoice creation permission is required.")
                if enquiry.payment_arrangement != RealEstateEnquiry.PaymentArrangement.CUSTOM:
                    raise ValidationError("Custom instalments require the Custom payment arrangement.")
                form = CustomInstalmentInvoiceForm(
                    request.POST if request.method == "POST" else None,
                    initial={"description": "Custom instalment - property media services"},
                )
                if request.method == "POST" and form.is_valid():
                    try:
                        invoice = create_custom_instalment_invoice(
                            enquiry=enquiry, amount=form.cleaned_data["amount"],
                            description=form.cleaned_data["description"], user=request.user,
                        )
                    except (ValidationError, ValueError) as exc:
                        form.add_error(None, exc if isinstance(exc, ValidationError) else str(exc))
                    else:
                        self.message_user(request, f"Created invoice {invoice.invoice_number} for EUR {invoice.total}.", level=messages.SUCCESS)
                        return self._redirect_to_enquiry(enquiry)
                enquiry.refresh_from_db()
                return TemplateResponse(request, "admin/realestate/custom_instalment.html", {
                    **self.admin_site.each_context(request),
                    "title": "Create custom instalment invoice", "enquiry": enquiry,
                    "form": form, "capacity": get_custom_instalment_capacity(enquiry),
                    "return_url": reverse("customadmin:realestate_realestateenquiry_change", args=(enquiry.pk,)),
                })

            if action == "apply-financial-adjustment":
                if not request.user.has_perm("realestate.apply_financial_adjustment"):
                    raise PermissionDenied(
                        "You do not have permission to apply financial adjustments."
                    )
                form = FinancialAdjustmentForm(
                    request.POST if request.method == "POST" else None,
                    initial={"request_token": uuid.uuid4()},
                )
                if request.method == "POST" and form.is_valid():
                    try:
                        adjustment, replacement, created = apply_realestate_financial_adjustment(
                            enquiry=enquiry,
                            adjustment_type=form.cleaned_data["adjustment_type"],
                            amount=form.cleaned_data["amount"],
                            customer_description=form.cleaned_data["customer_description"],
                            internal_reason=form.cleaned_data["internal_reason"],
                            user=request.user,
                            request_token=form.cleaned_data["request_token"],
                        )
                    except ValidationError as exc:
                        form.add_error(None, exc)
                    else:
                        suffix = (
                            f" Replacement invoice {replacement.invoice_number} was created."
                            if replacement
                            else ""
                        )
                        self.message_user(
                            request,
                            ("Financial adjustment applied." if created else "This adjustment was already applied.") + suffix,
                            level=messages.SUCCESS,
                        )
                        return self._redirect_to_enquiry(enquiry)
                return TemplateResponse(
                    request,
                    "admin/realestate/financial_adjustment.html",
                    {
                        **self.admin_site.each_context(request),
                        "form": form,
                        "title": "Apply financial adjustment",
                        "enquiry": enquiry,
                        "summary": get_realestate_financial_summary(enquiry),
                        "return_url": reverse(
                            "customadmin:realestate_realestateenquiry_change",
                            args=(enquiry.pk,),
                        ),
                    },
                )

            if action == "reverse-financial-adjustment":
                if not request.user.has_perm("realestate.reverse_financial_adjustment"):
                    raise PermissionDenied(
                        "You do not have permission to reverse financial adjustments."
                    )
                adjustment_id = request.GET.get("adjustment") or request.POST.get("adjustment")
                adjustment = enquiry.financial_adjustments.get(pk=adjustment_id)
                form = FinancialAdjustmentReversalForm(
                    request.POST if request.method == "POST" else None
                )
                if request.method == "POST" and form.is_valid():
                    try:
                        adjustment, replacement, changed = reverse_realestate_financial_adjustment(
                            adjustment=adjustment,
                            reason=form.cleaned_data["reason"],
                            user=request.user,
                        )
                    except ValidationError as exc:
                        form.add_error(None, exc)
                    else:
                        suffix = (
                            f" Replacement invoice {replacement.invoice_number} was created."
                            if replacement
                            else ""
                        )
                        self.message_user(
                            request,
                            ("Financial adjustment reversed." if changed else "This adjustment was already reversed.") + suffix,
                            level=messages.SUCCESS,
                        )
                        return self._redirect_to_enquiry(enquiry)
                return TemplateResponse(
                    request,
                    "admin/realestate/financial_adjustment.html",
                    {
                        **self.admin_site.each_context(request),
                        "form": form,
                        "title": "Reverse financial adjustment",
                        "enquiry": enquiry,
                        "adjustment": adjustment,
                        "summary": get_realestate_financial_summary(enquiry),
                        "return_url": reverse(
                            "customadmin:realestate_realestateenquiry_change",
                            args=(enquiry.pk,),
                        ),
                        "danger": True,
                    },
                )

            if action == "download-local-invoice":
                invoice = self._get_ops_invoice(enquiry, request)
                if not invoice:
                    raise ValidationError("No invoice is available.")
                response = HttpResponse(generate_invoice_pdf(invoice), content_type="application/pdf")
                response["Content-Disposition"] = f'attachment; filename="{build_invoice_filename(invoice)}"'
                return response

            if action == "download-cash-receipt":
                payment_id = request.GET.get("payment") or request.POST.get("payment")
                payment = RealEstatePayment.objects.select_related("invoice").get(
                    pk=payment_id,
                    invoice__enquiry=enquiry,
                )
                if not payment.cash_receipt_number:
                    raise ValidationError("The selected payment has no cash receipt.")
                response = HttpResponse(generate_cash_receipt_pdf(payment), content_type="application/pdf")
                response["Content-Disposition"] = f'attachment; filename="{build_receipt_filename(payment)}"'
                return response

            if action == "record-cash-payment":
                return self._record_ops_payment(request, enquiry, method=RealEstatePayment.Method.CASH)

            if action == "record-bank-payment":
                return self._record_ops_payment(request, enquiry, method=RealEstatePayment.Method.BANK_TRANSFER)

            if action == "issue-invoices":
                if request.method != "POST":
                    return self._confirm_action(
                        request, enquiry, action=action,
                        title="Issue invoice(s)",
                        message="This creates issued local invoice records for the selected payment arrangement.",
                    )
                created_or_existing = ensure_invoices_for_arrangement(enquiry)
                self.message_user(request, f"Prepared {len(created_or_existing)} invoice(s).", level=messages.SUCCESS)
                return self._redirect_to_enquiry(enquiry)

            if action == "send-deposit-request":
                if enquiry.payment_arrangement != RealEstateEnquiry.PaymentArrangement.DEPOSIT_THEN_BALANCE:
                    raise ValidationError("Deposit actions are unavailable for this payment arrangement.")
                if request.method != "POST":
                    return self._confirm_action(
                        request, enquiry, action=action,
                        title="Send deposit invoice",
                        message="This creates/reuses the deposit Checkout link and sends the deposit request email.",
                    )
                self.send_deposit_request_email(request, RealEstateEnquiry.objects.filter(pk=enquiry.pk))
                return self._redirect_to_enquiry(enquiry)

            invoice = self._get_ops_invoice(enquiry, request)

            if action == "create-send-stripe-invoice":
                if not invoice:
                    raise ValidationError("Issue a local invoice first.")
                if request.method != "POST":
                    return self._confirm_action(
                        request, enquiry, action=action, invoice=invoice,
                        title="Create/send Stripe invoice",
                        message=f"This creates or reuses the Stripe invoice for {invoice.invoice_number} and sends it to the client.",
                    )
                create_stripe_invoice(invoice, send=True)
                self.message_user(request, f"Stripe invoice prepared for {invoice.invoice_number}.", level=messages.SUCCESS)
                return self._redirect_to_enquiry(enquiry)

            if action == "send-invoice-issued-email":
                if not invoice:
                    raise ValidationError("No invoice is available.")
                if request.method != "POST":
                    return self._confirm_email_action(
                        request, enquiry, action=action, invoice=invoice,
                        title="Send invoice issued email", template_base="invoice_issued",
                    )
                self._send_single_realestate_email(
                    request, enquiry, template_base="invoice_issued",
                    subject=f"Property media invoice - {get_business_identity().display_name}",
                    description="Invoice email", invoice=invoice,
                )
                return self._redirect_to_enquiry(enquiry)

            if action == "send-payment-reminder-email":
                if not invoice or invoice.amount_outstanding <= 0:
                    raise ValidationError("No outstanding invoice is available.")
                if request.method != "POST":
                    return self._confirm_email_action(
                        request, enquiry, action=action, invoice=invoice,
                        title="Send payment reminder email", template_base="payment_reminder",
                    )
                self._send_single_realestate_email(
                    request, enquiry, template_base="payment_reminder",
                    subject=f"Payment reminder - {get_business_identity().display_name}",
                    description="Payment reminder email", invoice=invoice,
                )
                return self._redirect_to_enquiry(enquiry)

            if action == "send-overdue-payment-email":
                if not invoice or invoice.amount_outstanding <= 0:
                    raise ValidationError("No outstanding invoice is available.")
                if request.method != "POST":
                    return self._confirm_email_action(
                        request, enquiry, action=action, invoice=invoice,
                        title="Send overdue payment email", template_base="overdue_payment",
                    )
                self._send_single_realestate_email(
                    request, enquiry, template_base="overdue_payment",
                    subject=f"Overdue payment after shoot - {get_business_identity().display_name}",
                    description="Overdue payment email", invoice=invoice,
                )
                return self._redirect_to_enquiry(enquiry)

            if action == "send-payment-received-email":
                if not invoice or invoice.amount_outstanding != 0:
                    raise ValidationError("Payment received emails require a fully paid invoice.")
                if request.method != "POST":
                    return self._confirm_email_action(
                        request, enquiry, action=action, invoice=invoice,
                        title="Send payment received email", template_base="payment_received",
                    )
                self._send_single_realestate_email(
                    request, enquiry, template_base="payment_received",
                    subject=f"Payment received - {get_business_identity().display_name}",
                    description="Payment received email", invoice=invoice,
                )
                return self._redirect_to_enquiry(enquiry)

            if action == "send-cash-receipt-email":
                payment_id = request.GET.get("payment") or request.POST.get("payment")
                payment = RealEstatePayment.objects.select_related("invoice", "invoice__enquiry").get(
                    pk=payment_id,
                    invoice__enquiry=enquiry,
                    cash_receipt_number__gt="",
                )
                if request.method != "POST":
                    return self._confirm_email_action(
                        request, enquiry, action=action, invoice=payment.invoice,
                        title="Send cash receipt email", template_base="cash_receipt",
                    )
                self._send_single_realestate_email(
                    request, enquiry, template_base="cash_receipt",
                    subject=f"Cash payment receipt - {get_business_identity().display_name}",
                    description="Cash receipt email", invoice=payment.invoice,
                    payment=payment,
                )
                return self._redirect_to_enquiry(enquiry)

            if action == "send-stripe-reminder":
                if not invoice or not invoice.stripe_invoice_id:
                    raise ValidationError("No Stripe invoice is available for a reminder.")
                if request.method != "POST":
                    return self._confirm_action(
                        request, enquiry, action=action, invoice=invoice,
                        title="Send Stripe invoice reminder",
                        message=f"This sends a Stripe invoice reminder for {invoice.invoice_number}.",
                    )
                send_stripe_invoice(invoice)
                self.message_user(request, f"Stripe reminder sent for {invoice.invoice_number}.", level=messages.SUCCESS)
                return self._redirect_to_enquiry(enquiry)

            if action == "mark-stripe-paid-out-of-band":
                if not invoice:
                    raise ValidationError("No invoice is available.")
                if request.method != "POST":
                    return self._confirm_action(
                        request, enquiry, action=action, invoice=invoice, danger=True,
                        title="Mark Stripe invoice paid out of band",
                        message="This tells Stripe that the invoice was settled outside Stripe. No Stripe charge is created.",
                    )
                mark_stripe_invoice_paid_out_of_band(invoice, user=request.user)
                self.message_user(request, f"Stripe invoice marked paid out of band for {invoice.invoice_number}.", level=messages.SUCCESS)
                return self._redirect_to_enquiry(enquiry)

            if action == "send-confirmation-email":
                blocker = self._confirmation_blocker(enquiry)
                if blocker:
                    raise ValidationError(blocker)
                if request.method != "POST":
                    return self._confirm_email_action(
                        request, enquiry, action=action,
                        title="Send confirmation email", template_base="confirmation",
                    )
                self.send_confirmation_email(request, RealEstateEnquiry.objects.filter(pk=enquiry.pk))
                return self._redirect_to_enquiry(enquiry)

            if action == "send-delivery-email":
                if not can_release_realestate_delivery(enquiry):
                    raise ValidationError("Delivery is locked until payment is complete or an override is active.")
                if not enquiry.delivery_link:
                    raise ValidationError("Add a delivery link before sending the delivery email.")
                if request.method != "POST":
                    return self._confirm_action(
                        request, enquiry, action=action,
                        title="Send delivery email",
                        message="This sends the delivery email and records the release in the timeline.",
                    )
                self.send_delivery_email(request, RealEstateEnquiry.objects.filter(pk=enquiry.pk))
                return self._redirect_to_enquiry(enquiry)

            if action == "grant-delivery-override":
                form = DeliveryOverrideReasonForm(request.POST if request.method == "POST" else None)
                if request.method == "POST" and form.is_valid():
                    from .finance import grant_delivery_override
                    grant_delivery_override(enquiry, user=request.user, reason=form.cleaned_data["reason"])
                    self.message_user(request, "Delivery override granted.", level=messages.SUCCESS)
                    return self._redirect_to_enquiry(enquiry)
                return TemplateResponse(request, "admin/realestate/override_reason.html", {
                    **self.admin_site.each_context(request),
                    "form": form,
                    "title": "Grant delivery override",
                    "enquiry": enquiry,
                    "action": action,
                    "danger": True,
                })

            if action == "revoke-delivery-override":
                override_id = request.GET.get("override") or request.POST.get("override")
                override = enquiry.delivery_overrides.get(pk=override_id, revoked_at__isnull=True)
                form = RevokeOverrideForm(request.POST if request.method == "POST" else None)
                if request.method == "POST" and form.is_valid():
                    revoke_delivery_override(override, user=request.user, reason=form.cleaned_data["reason"])
                    self.message_user(request, "Delivery override revoked.", level=messages.SUCCESS)
                    return self._redirect_to_enquiry(enquiry)
                return TemplateResponse(request, "admin/realestate/override_reason.html", {
                    **self.admin_site.each_context(request),
                    "form": form,
                    "title": "Revoke delivery override",
                    "enquiry": enquiry,
                    "action": action,
                    "override": override,
                    "danger": True,
                })

            raise ValidationError("Unknown operation.")
        except PermissionDenied:
            raise
        except Exception as exc:
            self.message_user(request, str(exc), level=messages.ERROR)
            return self._redirect_to_enquiry(enquiry)

    def _get_reply_to(self):
        reply_to_email = get_realestate_reply_to_email()
        return [reply_to_email] if reply_to_email else []

    def _date_key(self, value):
        if value is None:
            return ""
        return value.isoformat() if hasattr(value, "isoformat") else str(value)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if formfield and db_field.name in self.booking_field_help_texts:
            formfield.help_text = self.booking_field_help_texts[db_field.name]
        return formfield

    def _build_base_context(self, enquiry):
        confirmed_or_preferred_date = enquiry.shoot_date or enquiry.preferred_date
        context = {
            "quote_total": enquiry.quoted_price,
            "shoot_date": self._isoformat_date(confirmed_or_preferred_date),
            "deposit_payment_link": enquiry.deposit_payment_link,
            "booking_agreement_link": enquiry.booking_agreement_link,
            "delivery_link": enquiry.delivery_link,
            "review_link": enquiry.review_link,
        }
        if enquiry.quoted_price is not None:
            try:
                context.update(calculate_realestate_deposit_amounts(enquiry))
            except ValueError:
                pass
        return context

    def _record_email_timeline_event(
        self,
        enquiry,
        request,
        *,
        template_base,
        email,
        context,
        status,
        notes="",
    ):
        event_config = self.EMAIL_TIMELINE_EVENTS.get(template_base)
        if not event_config:
            return
        event_type, title, reference_context_key = event_config
        try:
            record_timeline_event(
                enquiry,
                event_type,
                status=status,
                actor_type=RealEstateTimelineEvent.ActorType.ADMIN,
                title=title,
                notes=notes,
                email_template=template_base,
                recipient_email=email,
                reference_url=context.get(reference_context_key, "")
                if reference_context_key
                else "",
                stripe_session_id=getattr(enquiry, "stripe_deposit_session_id", "")
                if template_base == "deposit_request"
                else "",
                created_by=getattr(request, "user", None),
            )
        except Exception:
            logger.exception(
                "Failed to record real estate email timeline event. "
                "enquiry_id=%s template=%s status=%s",
                enquiry.pk,
                template_base,
                status,
            )
            if status == RealEstateTimelineEvent.EventStatus.SENT:
                warning = (
                    f"{enquiry}: the email was sent, but its timeline event could not "
                    "be recorded. Check server logs."
                )
            else:
                warning = (
                    f"{enquiry}: the email failed, and its failure timeline event could "
                    "not be recorded. Check server logs."
                )
            self.message_user(request, warning, level=messages.WARNING)
            return False
        return True

    def _send_email_action(
        self,
        request,
        queryset,
        *,
        subject,
        template_base,
        description,
        extra_context=None,
        warning_messages=None,
        required_context=None,
        attachment_builder=None,
    ):
        sent_count = 0
        failed_count = 0
        skipped_count = 0
        warnings = []

        for enquiry in queryset:
            quotation_snapshot = None
            email = str(getattr(enquiry, "email", "") or "").strip()
            if not email:
                skipped_count += 1
                warnings.append(
                    f"{enquiry}: skipped because no client email is available."
                )
                continue

            context = self._build_base_context(enquiry)
            if extra_context:
                context.update(extra_context(enquiry))

            missing_requirements = []
            if required_context:
                missing_requirements = [
                    label
                    for label, value in required_context(enquiry, context)
                    if not value
                ]
            if missing_requirements:
                skipped_count += 1
                missing_verb = "are" if len(missing_requirements) > 1 else "is"
                warnings.append(
                    f"{enquiry}: skipped because {', '.join(missing_requirements)} "
                    f"{missing_verb} missing."
                )
                continue

            if warning_messages:
                enquiry_warnings = [
                    message
                    for message in warning_messages(enquiry, context)
                    if message
                ]
                for message in enquiry_warnings:
                    warnings.append(f"{enquiry}: {message}")

            try:
                attachments = []
                if attachment_builder:
                    attachments = attachment_builder(enquiry, context)
                if template_base == "booking_agreement":
                    issued_context = enquiry.booking_agreement_snapshots.first().context
                    for key in ("package_name", "total_required", "deposit_amount", "balance_due",
                                "payment_due_date", "expected_payment_method", "vat_registered", "vat_notice"):
                        context[key] = issued_context[key]
                email_context = build_realestate_email_context(enquiry, **context)
                rendered_text = None
                rendered_html = None
                if template_base == "quote":
                    rendered_text, rendered_html = render_templated_email_content(
                        template_base,
                        email_context,
                    )
                    email_context = json.loads(
                        json.dumps(email_context, cls=DjangoJSONEncoder)
                    )
                    quotation_snapshot = RealEstateQuotationSnapshot.objects.create(
                        enquiry=enquiry,
                        catalogue_version=enquiry.catalogue_version,
                        subject=subject,
                        recipient_email=email,
                        context=email_context,
                        rendered_text=rendered_text,
                        rendered_html=rendered_html,
                        created_by=getattr(request, "user", None),
                    )
                send_templated_email(
                    subject=subject,
                    to=[email],
                    template_base=template_base,
                    context=email_context,
                    reply_to=self._get_reply_to(),
                    attachments=attachments,
                    rendered_text=rendered_text,
                    rendered_html=rendered_html,
                )
                self._record_email_timeline_event(
                    enquiry,
                    request,
                    template_base=template_base,
                    email=email,
                    context=context,
                    status=RealEstateTimelineEvent.EventStatus.SENT,
                )
                sent_count += 1
            except Exception as exc:
                failed_count += 1
                failure_notes = f"{exc.__class__.__name__}: {exc}"
                if quotation_snapshot is not None:
                    failure_notes = (
                        f"{failure_notes}; immutable quotation snapshot "
                        f"#{quotation_snapshot.pk} retained; delivery not confirmed"
                    )
                    logger.exception(
                        "Quote email delivery failed after immutable snapshot creation. "
                        "enquiry_id=%s snapshot_id=%s",
                        enquiry.pk,
                        quotation_snapshot.pk,
                    )
                self._record_email_timeline_event(
                    enquiry,
                    request,
                    template_base=template_base,
                    email=email,
                    context=context,
                    status=RealEstateTimelineEvent.EventStatus.FAILED,
                    notes=failure_notes,
                )
                if template_base == "quote" and quotation_snapshot is None:
                    warnings.append(
                        f"{enquiry}: quote was not sent because preparation or immutable "
                        f"snapshot persistence failed ({exc.__class__.__name__}: {exc})."
                    )
                elif quotation_snapshot is not None:
                    warnings.append(
                        f"{enquiry}: quote delivery failed after immutable snapshot "
                        f"#{quotation_snapshot.pk} was stored. No successful quote-sent "
                        "event was recorded; review delivery before retrying."
                    )
                else:
                    warnings.append(
                        f"{enquiry}: {description.lower()} failed "
                        f"({exc.__class__.__name__}: {exc})."
                    )

        if sent_count:
            self.message_user(
                request,
                f"{description} sent for {sent_count} enquiry(s).",
                level=messages.SUCCESS,
            )
        if skipped_count:
            self.message_user(
                request,
                f"Skipped {skipped_count} enquiry(s) because required data was missing.",
                level=messages.WARNING,
            )
        if failed_count:
            self.message_user(
                request,
                f"{description} failed for {failed_count} enquiry(s).",
                level=messages.ERROR,
            )
        if warnings:
            preview = "; ".join(warnings[:3])
            if len(warnings) > 3:
                preview = f"{preview}; plus {len(warnings) - 3} more."
            self.message_user(request, preview, level=messages.WARNING)

    @admin.action(description="Send quote email")
    def send_quote_email(self, request, queryset):
        self._send_email_action(
            request,
            queryset,
            subject=f"Your property media quote - {get_business_identity().display_name}",
            template_base="quote",
            description="Quote email",
        )

    @admin.action(description="Send booking agreement email")
    def send_booking_agreement_email(self, request, queryset):
        self._send_email_action(
            request,
            queryset,
            subject=f"Booking Agreement for your property media booking - {get_business_identity().display_name}",
            template_base="booking_agreement",
            description="Booking agreement email",
            required_context=lambda enquiry, context: [
                (requirement, False)
                for requirement in booking_agreement_missing_requirements(enquiry, for_customer=True)
            ],
            attachment_builder=lambda enquiry, context: [
                (
                    build_booking_agreement_filename(enquiry),
                    generate_booking_agreement_pdf(
                        enquiry,
                        create_new_version=True,
                        for_customer=True,
                        created_by=request.user,
                    ),
                    "application/pdf",
                )
            ],
        )


    @admin.action(description="Send deposit request email")
    def send_deposit_request_email(self, request, queryset):
        sent_count = 0
        failed_count = 0
        skipped_count = 0
        paid_count = 0
        warnings = []

        for enquiry in queryset:
            if enquiry.payment_arrangement != RealEstateEnquiry.PaymentArrangement.DEPOSIT_THEN_BALANCE:
                skipped_count += 1
                warnings.append(
                    f"{enquiry}: deposit actions are unavailable for the selected payment arrangement."
                )
                continue
            email = str(getattr(enquiry, "email", "") or "").strip()
            if not email:
                skipped_count += 1
                warnings.append(f"{enquiry}: skipped because no client email is available.")
                continue
            if not getattr(enquiry, "booking_agreement_received", False):
                skipped_count += 1
                warnings.append(
                    f"{enquiry}: skipped because signed booking agreement received is missing."
                )
                continue
            if enquiry.quoted_price is None:
                skipped_count += 1
                warnings.append(f"{enquiry}: skipped because quoted price is missing.")
                continue

            context = self._build_base_context(enquiry)
            try:
                checkout = prepare_realestate_deposit_checkout_session(enquiry)
            except Exception as exc:
                logger.exception(
                    "Real estate deposit checkout preparation failed. enquiry_id=%s",
                    enquiry.pk,
                )
                failed_count += 1
                warnings.append(
                    f"{enquiry}: deposit checkout preparation failed "
                    f"({exc.__class__.__name__}: {exc})."
                )
                continue
            if checkout.payment_already_exists:
                paid_count += 1
                warnings.append(
                    f"{enquiry}: the deposit payment is already recorded; "
                    "no payment request email was sent."
                )
                continue
            context["deposit_payment_link"] = checkout.checkout_url

            try:
                send_templated_email(
                    subject=f"Booking deposit request - {get_business_identity().display_name}",
                    to=[email],
                    template_base="deposit_request",
                    context=build_realestate_email_context(enquiry, **context),
                    reply_to=self._get_reply_to(),
                )
                self._record_email_timeline_event(
                    enquiry,
                    request,
                    template_base="deposit_request",
                    email=email,
                    context=context,
                    status=RealEstateTimelineEvent.EventStatus.SENT,
                )
                sent_count += 1
            except Exception as exc:
                failed_count += 1
                self._record_email_timeline_event(
                    enquiry,
                    request,
                    template_base="deposit_request",
                    email=email,
                    context=context,
                    status=RealEstateTimelineEvent.EventStatus.FAILED,
                    notes=f"{exc.__class__.__name__}: {exc}",
                )
                warnings.append(
                    f"{enquiry}: deposit request email failed ({exc.__class__.__name__}: {exc})."
                )

        if sent_count:
            self.message_user(
                request,
                f"Deposit request email sent for {sent_count} enquiry(s).",
                level=messages.SUCCESS,
            )
        if skipped_count:
            self.message_user(
                request,
                f"Skipped {skipped_count} enquiry(s) because required data was missing.",
                level=messages.WARNING,
            )
        if paid_count:
            self.message_user(
                request,
                f"Payment already exists for {paid_count} enquiry(s); no deposit request email was sent.",
                level=messages.INFO,
            )
        if failed_count:
            self.message_user(
                request,
                f"Deposit request email failed for {failed_count} enquiry(s).",
                level=messages.ERROR,
            )
        if warnings:
            preview = "; ".join(warnings[:3])
            if len(warnings) > 3:
                preview = f"{preview}; plus {len(warnings) - 3} more."
            self.message_user(request, preview, level=messages.WARNING)

    @admin.action(description="Send confirmation email")
    def send_confirmation_email(self, request, queryset):
        eligible = []
        blocked = []
        for enquiry in queryset:
            blocker = self._confirmation_blocker(enquiry)
            if blocker:
                blocked.append(f"{enquiry}: {blocker}")
            else:
                eligible.append(enquiry.pk)
        for warning in blocked[:3]:
            self.message_user(request, warning, level=messages.ERROR)
        if len(blocked) > 3:
            self.message_user(request, f"Plus {len(blocked) - 3} more blocked confirmation email(s).", level=messages.ERROR)
        queryset = queryset.filter(pk__in=eligible)
        if not eligible:
            return
        self._send_email_action(
            request,
            queryset,
            subject=f"Property shoot confirmed - {get_business_identity().display_name}",
            template_base="confirmation",
            description="Confirmation email",
        )

    @admin.action(description="Issue invoices for payment arrangement")
    def issue_arrangement_invoices(self, request, queryset):
        count = 0
        for enquiry in queryset:
            try:
                count += len(ensure_invoices_for_arrangement(enquiry))
            except Exception as exc:
                self.message_user(request, f"{enquiry}: {exc}", level=messages.ERROR)
        if count:
            self.message_user(request, f"Prepared {count} invoice(s).", level=messages.SUCCESS)

    @admin.action(description="Send delivery email")
    def send_delivery_email(self, request, queryset):
        eligible = []
        blocked = 0
        for enquiry in queryset:
            if can_release_realestate_delivery(enquiry) and enquiry.delivery_link:
                eligible.append(enquiry.pk)
            else:
                blocked += 1
        if blocked:
            self.message_user(
                request,
                f"Blocked delivery for {blocked} enquiry(s): payment is locked or no MyAirBridge/fallback link is stored.",
                level=messages.ERROR,
            )
        queryset = queryset.filter(pk__in=eligible)
        if not eligible:
            return
        self._send_email_action(
            request,
            queryset,
            subject=f"Your property media is ready - {get_business_identity().display_name}",
            template_base="delivery",
            description="Delivery email",
        )

    @admin.action(description="Create balance payment Checkout")
    def create_balance_checkout(self, request, queryset):
        created = 0
        for enquiry in queryset:
            try:
                create_realestate_balance_checkout_session(enquiry)
            except Exception as exc:
                self.message_user(request, f"{enquiry}: {exc}", level=messages.ERROR)
            else:
                created += 1
        if created:
            self.message_user(request, f"Created balance Checkout for {created} enquiry(s).", level=messages.SUCCESS)

    @admin.action(description="Send follow-up email")
    def send_follow_up_email(self, request, queryset):
        self._send_email_action(
            request,
            queryset,
            subject=f"A quick follow-up - {get_business_identity().display_name}",
            template_base="follow_up",
            description="Follow-up email",
            warning_messages=lambda enquiry, context: [
                "Review CTA omitted because no review link is stored."
                if not context.get("review_link")
                else ""
            ],
        )

    @admin.action(description="Send weather reschedule email")
    def send_weather_reschedule_email(self, request, queryset):
        self._send_email_action(
            request,
            queryset,
            subject=f"Weather update for your property shoot - {get_business_identity().display_name}",
            template_base="weather_reschedule",
            description="Weather reschedule email",
            extra_context=lambda enquiry: {
                "shoot_date": self._isoformat_date(
                    enquiry.shoot_date or enquiry.preferred_date
                ),
                "new_date": self._isoformat_date(enquiry.proposed_shoot_date),
            },
            required_context=lambda enquiry, context: [
                ("a confirmed shoot date", context.get("shoot_date")),
                ("a proposed new shoot date", context.get("new_date")),
            ],
        )

    @admin.action(description="Send thank-you email")
    def send_thank_you_email(self, request, queryset):
        self._send_email_action(
            request,
            queryset,
            subject=f"Thank you from {get_business_identity().display_name}",
            template_base="thank_you",
            description="Thank-you email",
            warning_messages=lambda enquiry, context: [
                "Review CTA omitted because no review link is stored."
                if not context.get("review_link")
                else ""
            ],
        )

    def save_model(self, request, obj, form, change):
        previous = None
        if change and obj.pk:
            previous = RealEstateEnquiry.objects.filter(pk=obj.pk).first()

        if (
            previous
            and previous.status != RealEstateEnquiry.Status.COMPLETED
            and obj.status == RealEstateEnquiry.Status.COMPLETED
        ):
            obj._completion_actor = request.user
        super().save_model(request, obj, form, change)

        if previous is None:
            return

        if (
            not previous.booking_agreement_received
            and obj.booking_agreement_received
        ):
            record_timeline_event(
                obj,
                RealEstateTimelineEvent.EventType.BOOKING_AGREEMENT_RECEIVED,
                status=RealEstateTimelineEvent.EventStatus.COMPLETED,
                actor_type=RealEstateTimelineEvent.ActorType.ADMIN,
                title="Booking agreement marked as received",
                created_by=getattr(request, "user", None),
            )

        shoot_date_key = self._date_key(obj.shoot_date)
        previous_shoot_date_key = self._date_key(previous.shoot_date)
        if shoot_date_key and shoot_date_key != previous_shoot_date_key:
            record_timeline_event(
                obj,
                RealEstateTimelineEvent.EventType.SHOOT_SCHEDULED,
                status=RealEstateTimelineEvent.EventStatus.COMPLETED,
                actor_type=RealEstateTimelineEvent.ActorType.ADMIN,
                title="Shoot scheduled",
                notes=f"Shoot date: {shoot_date_key}",
                created_by=getattr(request, "user", None),
            )


@admin.register(RealEstateTimelineEvent, site=custom_admin_site)
class RealEstateTimelineEventAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "enquiry",
        "event_type",
        "status",
        "actor_type",
        "title",
        "created_by",
    )
    list_filter = (
        "enquiry",
        "event_type",
        "status",
        "actor_type",
        "created_at",
    )
    search_fields = (
        "title",
        "notes",
        "recipient_email",
        "enquiry__name",
        "enquiry__email",
        "enquiry__property_address",
    )
    readonly_fields = (
        "created_at",
    )


class ManualPaymentForm(forms.Form):
    amount = forms.DecimalField(min_value=0.01, decimal_places=2, max_digits=10)
    received_at = forms.DateTimeField(initial=timezone.now)
    method = forms.ChoiceField(choices=(
        (RealEstatePayment.Method.CASH, "Cash"),
        (RealEstatePayment.Method.BANK_TRANSFER, "Bank transfer"),
        (RealEstatePayment.Method.OTHER, "Other"),
    ))
    payer_reference = forms.CharField(max_length=255)
    bank_lodgement_reference = forms.CharField(max_length=255, required=False)
    notes = forms.CharField(widget=forms.Textarea)


@admin.register(RealEstateFinancialAdjustment, site=custom_admin_site)
class RealEstateFinancialAdjustmentAdmin(admin.ModelAdmin):
    list_display = (
        "enquiry",
        "adjustment_type",
        "amount",
        "customer_description",
        "state",
        "created_by",
        "created_at",
    )
    list_filter = ("adjustment_type", "reversed_at")
    search_fields = (
        "enquiry__name",
        "enquiry__property_address",
        "customer_description",
        "internal_reason",
    )
    readonly_fields = tuple(
        field.name for field in RealEstateFinancialAdjustment._meta.fields
    )

    @admin.display(description="State")
    def state(self, obj):
        return "Active" if obj.is_active else "Reversed"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RealEstateInvoice, site=custom_admin_site)
class RealEstateInvoiceAdmin(admin.ModelAdmin):
    exclude = ("stripe_sync_data", "stripe_sync_lock_token", "stripe_sync_lock_until")
    def has_add_permission(self, request):
        # Numbering and debt validation belong to the enquiry finance workflows.
        return False

    list_display = ("invoice_number", "enquiry", "invoice_type", "status", "total", "stripe_sync_state", "issued_at", "paid_at")
    list_filter = ("invoice_type", "status", "currency", "enquiry", "stripe_sync_state")
    search_fields = ("invoice_number", "customer_name_snapshot", "property_reference_snapshot")
    actions = (
        "record_manual_payment_action", "download_invoice_pdf",
        "create_stripe_invoice_action", "create_and_send_stripe_invoice_action",
        "send_stripe_reminder_action", "mark_stripe_paid_out_of_band_action",
        "void_local_invoices_action",
    )

    @admin.display(description="Amount paid")
    def amount_paid_display(self, obj):
        return obj.amount_paid if obj else Decimal("0")

    @admin.display(description="Amount outstanding")
    def amount_outstanding_display(self, obj):
        return obj.amount_outstanding if obj else Decimal("0")

    @admin.display(description="Stripe hosted invoice")
    def stripe_hosted_link(self, obj):
        return format_html('<a href="{}" target="_blank" rel="noopener noreferrer">Open invoice</a>', obj.stripe_hosted_invoice_url) if obj and obj.stripe_hosted_invoice_url else "—"

    @admin.display(description="Stripe PDF")
    def stripe_pdf_link(self, obj):
        return format_html('<a href="{}" target="_blank" rel="noopener noreferrer">Download Stripe PDF</a>', obj.stripe_invoice_pdf_url) if obj and obj.stripe_invoice_pdf_url else "—"

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.status != RealEstateInvoice.Status.DRAFT:
            return tuple(field.name for field in obj._meta.fields if field.name not in self.exclude) + (
                "amount_paid_display", "amount_outstanding_display", "stripe_hosted_link", "stripe_pdf_link",
                "stripe_recovery_guidance",
            )
        return (
            "invoice_number", "created_at", "updated_at", "paid_at",
            "supersedes",
            "amount_paid_display", "amount_outstanding_display", "stripe_hosted_link", "stripe_pdf_link",
            "stripe_sync_state", "stripe_recovery_guidance",
        )

    @admin.display(description="Stripe recovery / retry")
    def stripe_recovery_guidance(self, obj):
        if obj and obj.stripe_sync_state == RealEstateInvoice.StripeSyncState.RECOVERY:
            from .stripe_sync import RECOVERY_INSTRUCTIONS
            return RECOVERY_INSTRUCTIONS
        return (
            "Retry Create and send to resume the saved operation. Unconfirmed operations may be "
            "retried only within 23 hours of their first attempt. For an older or historical "
            "unknown outcome, review Stripe and request reconciliation; do not clear references or recreate."
        )

    def has_delete_permission(self, request, obj=None):
        return not obj or (
            obj.status == RealEstateInvoice.Status.DRAFT and not obj.supersedes_id
        )

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    @admin.action(
        description="Void selected unpaid local-only invoices",
        permissions=("change",),
    )
    def void_local_invoices_action(self, request, queryset):
        if "confirm_void_local_invoices" not in request.POST:
            return TemplateResponse(
                request,
                "admin/realestate/void_local_invoices.html",
                {
                    **self.admin_site.each_context(request),
                    "invoices": queryset.select_related("enquiry"),
                    "title": "Confirm invoice void",
                },
            )

        voided_count = 0
        for invoice in queryset.select_related("enquiry"):
            try:
                _invoice, changed = void_local_realestate_invoice(
                    invoice,
                    user=request.user,
                )
            except ValidationError as exc:
                self.message_user(
                    request,
                    f"{invoice.invoice_number}: {' '.join(exc.messages)}",
                    level=messages.ERROR,
                )
            except PermissionDenied as exc:
                self.message_user(
                    request,
                    f"{invoice.invoice_number}: {exc}",
                    level=messages.ERROR,
                )
            else:
                voided_count += int(changed)
        if voided_count:
            self.message_user(
                request,
                f"Voided {voided_count} local invoice(s).",
                level=messages.SUCCESS,
            )

    @admin.action(description="Create Stripe invoice")
    def create_stripe_invoice_action(self, request, queryset):
        for invoice in queryset:
            try:
                create_stripe_invoice(invoice)
            except Exception as exc:
                self.message_user(request, f"{invoice}: {exc}", level=messages.ERROR)

    @admin.action(description="Create and send Stripe invoice")
    def create_and_send_stripe_invoice_action(self, request, queryset):
        for invoice in queryset:
            try:
                create_stripe_invoice(invoice, send=True)
            except Exception as exc:
                self.message_user(request, f"{invoice}: {exc}", level=messages.ERROR)

    @admin.action(description="Mark Stripe invoice paid out of band")
    def mark_stripe_paid_out_of_band_action(self, request, queryset):
        if "confirm_out_of_band" not in request.POST:
            return TemplateResponse(request, "admin/realestate/mark_out_of_band.html", {
                **self.admin_site.each_context(request), "invoices": queryset,
                "title": "Confirm Stripe out-of-band settlement",
            })
        for invoice in queryset:
            try:
                mark_stripe_invoice_paid_out_of_band(invoice, user=request.user)
            except Exception as exc:
                self.message_user(request, f"{invoice}: {exc}", level=messages.ERROR)

    @admin.action(description="Send Stripe invoice reminder")
    def send_stripe_reminder_action(self, request, queryset):
        for invoice in queryset:
            try:
                send_stripe_invoice(invoice)
            except Exception as exc:
                self.message_user(request, f"{invoice}: {exc}", level=messages.ERROR)

    @admin.action(description="Record cash/bank/other payment")
    def record_manual_payment_action(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(request, "Select exactly one invoice.", level=messages.ERROR)
            return
        invoice = queryset.get()
        form = ManualPaymentForm(request.POST if "confirm_manual_payment" in request.POST else None)
        if form.is_valid():
            try:
                payment, _ = record_realestate_payment(
                    invoice=invoice,
                    amount=form.cleaned_data["amount"],
                    method=form.cleaned_data["method"],
                    paid_at=form.cleaned_data["received_at"],
                    recorded_by=request.user,
                    external_reference=form.cleaned_data["payer_reference"],
                    bank_lodgement_reference=form.cleaned_data["bank_lodgement_reference"],
                    notes=form.cleaned_data["notes"],
                )
            except Exception as exc:
                form.add_error(None, str(exc))
            else:
                self.message_user(request, f"Payment recorded for {invoice.invoice_number}.", level=messages.SUCCESS)
                return None
        return TemplateResponse(request, "admin/realestate/manual_payment.html", {
            **self.admin_site.each_context(request), "form": form, "invoice": invoice,
            "title": f"Record payment for {invoice.invoice_number}",
        })

    @admin.action(description="Download invoice PDF")
    def download_invoice_pdf(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(request, "Select exactly one invoice.", level=messages.ERROR)
            return None
        invoice = queryset.get()
        response = HttpResponse(generate_invoice_pdf(invoice), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{build_invoice_filename(invoice)}"'
        return response


@admin.register(RealEstatePayment, site=custom_admin_site)
class RealEstatePaymentAdmin(admin.ModelAdmin):
    list_display = ("enquiry_display", "invoice", "amount", "currency", "method", "status", "reversal_status", "reversed_amount", "paid_at", "remaining_balance", "out_of_band_display", "cash_receipt_number", "recorded_by")
    list_filter = ("method", "status", "reversal_status", "currency", "invoice__enquiry")
    search_fields = ("invoice__invoice_number", "external_reference", "cash_receipt_number", "stripe_checkout_session_id")
    actions = ("download_cash_receipt",)

    @admin.display(description="Enquiry")
    def enquiry_display(self, obj):
        return obj.invoice.enquiry

    @admin.display(description="Remaining balance")
    def remaining_balance(self, obj):
        return obj.invoice.amount_outstanding

    @admin.display(boolean=True, description="Stripe out of band")
    def out_of_band_display(self, obj):
        return bool(obj.invoice.stripe_marked_paid_out_of_band_at)

    @admin.action(description="Download cash receipt PDF")
    def download_cash_receipt(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(request, "Select exactly one cash payment.", level=messages.ERROR)
            return None
        payment = queryset.select_related("invoice").get()
        if not payment.cash_receipt_number:
            self.message_user(request, "The selected payment has no cash receipt.", level=messages.ERROR)
            return None
        response = HttpResponse(generate_cash_receipt_pdf(payment), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{build_receipt_filename(payment)}"'
        return response

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.status == RealEstatePayment.Status.SUCCEEDED:
            reversal_fields = {
                "reversal_status",
                "reversed_amount",
                "reversed_at",
                "reversal_reference",
            }
            return tuple(
                field.name
                for field in obj._meta.fields
                if field.name not in reversal_fields
            )
        return ("created_at", "updated_at", "cash_receipt_number")

    def has_delete_permission(self, request, obj=None):
        return not obj or obj.status != RealEstatePayment.Status.SUCCEEDED

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


class RevokeOverrideForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea)


class DeliveryOverrideReasonForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea)


@admin.register(RealEstateDeliveryOverride, site=custom_admin_site)
class RealEstateDeliveryOverrideAdmin(admin.ModelAdmin):
    list_display = ("enquiry", "created_by", "created_at", "revoked_at")
    readonly_fields = ("created_by", "created_at", "revoked_by", "revoked_at", "revocation_reason")
    actions = ("revoke_override_action",)

    def save_model(self, request, obj, form, change):
        if change:
            raise forms.ValidationError("Delivery overrides cannot be edited; revoke the override instead.")
        if not str(obj.reason or "").strip():
            raise forms.ValidationError("An override reason is required.")
        obj.created_by = request.user
        super().save_model(request, obj, form, change)
        record_timeline_event(
            obj.enquiry, RealEstateTimelineEvent.EventType.DELIVERY_OVERRIDE_GRANTED,
            actor_type=RealEstateTimelineEvent.ActorType.ADMIN,
            title="Delivery override granted", notes=obj.reason, created_by=request.user,
        )

    @admin.action(description="Revoke selected delivery override")
    def revoke_override_action(self, request, queryset):
        form = RevokeOverrideForm(request.POST if "confirm_override_revocation" in request.POST else None)
        if form.is_valid():
            for override in queryset:
                revoke_delivery_override(override, user=request.user, reason=form.cleaned_data["reason"])
            self.message_user(request, f"Revoked {queryset.count()} override(s).", level=messages.SUCCESS)
            return None
        return TemplateResponse(request, "admin/realestate/revoke_override.html", {
            **self.admin_site.each_context(request), "form": form, "overrides": queryset,
            "title": "Revoke delivery override",
        })


class RealEstateDeliveryRecipientInline(admin.TabularInline):
    model = RealEstateDeliveryRecipient
    extra = 0
    show_change_link = True
    fields = (
        "display_name",
        "email",
        "role",
        "public_id",
        "revoked_at",
        "first_accessed_at",
        "last_accessed_at",
    )
    readonly_fields = (
        "public_id",
        "revoked_at",
        "first_accessed_at",
        "last_accessed_at",
    )


class RealEstateDeliverableInline(admin.TabularInline):
    model = RealEstateDeliverable
    extra = 0
    show_change_link = True
    fields = (
        "display_name",
        "category",
        "version",
        "file_size",
        "mime_type",
        "is_active",
        "available_at",
        "sort_order",
    )
    readonly_fields = (
        "display_name",
        "category",
        "version",
        "file_size",
        "mime_type",
        "is_active",
        "available_at",
        "sort_order",
    )

    def has_add_permission(self, request, obj=None):
        return False


class RequiredReasonForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea, min_length=3)


@admin.register(RealEstateDelivery, site=custom_admin_site)
class RealEstateDeliveryAdmin(admin.ModelAdmin):
    change_form_template = "admin/realestate/delivery/change_form.html"
    list_display = (
        "public_title",
        "enquiry",
        "status",
        "portal_enabled",
        "available_from",
        "expires_at",
    )
    list_filter = ("status", "portal_enabled")
    search_fields = ("public_title", "enquiry__name", "enquiry__company_name")
    autocomplete_fields = ("enquiry",)
    inlines = (RealEstateDeliveryRecipientInline, RealEstateDeliverableInline)
    readonly_fields = (
        "status",
        "portal_enabled",
        "published_at",
        "revoked_at",
        "revoked_by",
        "revocation_reason",
        "created_by",
        "created_at",
        "updated_at",
    )

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    def get_urls(self):
        return [
            path(
                "<path:object_id>/uploads/",
                self.admin_site.admin_view(self.upload_view),
                name="realestate_realestatedelivery_uploads",
            ),
            path(
                "<path:object_id>/preview/",
                self.admin_site.admin_view(self.preview_view),
                name="realestate_realestatedelivery_preview",
            ),
            path(
                "<path:object_id>/activate/",
                self.admin_site.admin_view(self.activate_view),
                name="realestate_realestatedelivery_activate",
            ),
            path(
                "<path:object_id>/revoke/",
                self.admin_site.admin_view(self.revoke_view),
                name="realestate_realestatedelivery_revoke",
            ),
            path(
                "<path:object_id>/archive/",
                self.admin_site.admin_view(self.archive_view),
                name="realestate_realestatedelivery_archive",
            ),
        ] + super().get_urls()

    def upload_view(self, request, object_id):
        delivery = self.get_object(request, object_id)
        if not delivery or not self.has_change_permission(request, delivery):
            raise PermissionDenied
        return TemplateResponse(
            request,
            "admin/realestate/delivery/uploads.html",
            {
                **self.admin_site.each_context(request),
                "title": "Upload delivery media",
                "delivery": delivery,
                "categories": RealEstateDeliverable.Category.choices,
                "max_file_size": get_max_size(),
            },
        )

    def preview_view(self, request, object_id):
        delivery = self.get_object(request, object_id)
        if not delivery or not self.has_view_permission(request, delivery):
            raise PermissionDenied
        response = HttpResponseRedirect(build_staff_preview_url(delivery, request.user))
        response["Cache-Control"] = "private, no-store"
        response["Referrer-Policy"] = "no-referrer"
        return response

    def archive_view(self, request, object_id):
        delivery = self.get_object(request, object_id)
        if not delivery or not request.user.has_perm(
            "realestate.archive_realestatedelivery"
        ):
            raise PermissionDenied
        if request.method == "POST":
            if delivery.status == RealEstateDelivery.Status.ARCHIVED:
                self.message_user(
                    request,
                    "Portal delivery was already archived.",
                    messages.INFO,
                )
                return HttpResponseRedirect(
                    reverse(
                        "customadmin:realestate_realestatedelivery_change",
                        args=(delivery.pk,),
                    )
                )
            delivery.status = RealEstateDelivery.Status.ARCHIVED
            delivery.portal_enabled = False
            delivery.save(update_fields=("status", "portal_enabled", "updated_at"))
            record_timeline_event(
                delivery.enquiry,
                RealEstateTimelineEvent.EventType.NOTE,
                actor_type=RealEstateTimelineEvent.ActorType.ADMIN,
                title="Portal delivery archived",
                notes=f"Delivery ID: {delivery.pk}",
                created_by=request.user,
            )
            self.message_user(request, "Portal delivery archived.", messages.SUCCESS)
            return HttpResponseRedirect(
                reverse(
                    "customadmin:realestate_realestatedelivery_change",
                    args=(delivery.pk,),
                )
            )
        return TemplateResponse(
            request,
            "admin/realestate/delivery/confirm.html",
            {
                **self.admin_site.each_context(request),
                "title": "Archive portal delivery",
                "message": "Recipient access will stop. Media is not deleted.",
                "delivery": delivery,
                "danger": True,
            },
        )

    def activate_view(self, request, object_id):
        delivery = self.get_object(request, object_id)
        if not delivery or not request.user.has_perm(
            "realestate.activate_realestatedelivery"
        ):
            raise PermissionDenied
        if request.method == "POST":
            try:
                activate_delivery(delivery, actor=request.user)
            except Exception as exc:
                self.message_user(request, str(exc), level=messages.ERROR)
            else:
                self.message_user(request, "Portal delivery activated.", messages.SUCCESS)
            return HttpResponseRedirect(
                reverse(
                    "customadmin:realestate_realestatedelivery_change",
                    args=(delivery.pk,),
                )
            )
        return TemplateResponse(
            request,
            "admin/realestate/delivery/confirm.html",
            {
                **self.admin_site.each_context(request),
                "title": "Activate portal delivery",
                "message": (
                    "This grants access to active recipients if all authoritative "
                    "release checks continue to pass."
                ),
                "delivery": delivery,
                "danger": False,
            },
        )

    def revoke_view(self, request, object_id):
        delivery = self.get_object(request, object_id)
        if not delivery or not request.user.has_perm(
            "realestate.revoke_realestatedelivery"
        ):
            raise PermissionDenied
        form = RequiredReasonForm(request.POST or None)
        if request.method == "POST" and form.is_valid():
            if delivery.status == RealEstateDelivery.Status.REVOKED:
                self.message_user(
                    request,
                    "Portal delivery was already revoked.",
                    messages.INFO,
                )
                return HttpResponseRedirect(
                    reverse(
                        "customadmin:realestate_realestatedelivery_change",
                        args=(delivery.pk,),
                    )
                )
            delivery.status = RealEstateDelivery.Status.REVOKED
            delivery.portal_enabled = False
            delivery.revoked_at = timezone.now()
            delivery.revoked_by = request.user
            delivery.revocation_reason = form.cleaned_data["reason"]
            delivery.save(
                update_fields=(
                    "status",
                    "portal_enabled",
                    "revoked_at",
                    "revoked_by",
                    "revocation_reason",
                    "updated_at",
                )
            )
            record_timeline_event(
                delivery.enquiry,
                RealEstateTimelineEvent.EventType.NOTE,
                actor_type=RealEstateTimelineEvent.ActorType.ADMIN,
                title="Portal delivery revoked",
                notes=form.cleaned_data["reason"],
                created_by=request.user,
            )
            self.message_user(request, "Portal delivery revoked.", messages.SUCCESS)
            return HttpResponseRedirect(
                reverse(
                    "customadmin:realestate_realestatedelivery_change",
                    args=(delivery.pk,),
                )
            )
        return TemplateResponse(
            request,
            "admin/realestate/delivery/confirm.html",
            {
                **self.admin_site.each_context(request),
                "title": "Revoke portal delivery",
                "message": "All recipient sessions will stop working immediately.",
                "delivery": delivery,
                "danger": True,
                "form": form,
            },
        )


@admin.register(RealEstateDeliveryRecipient, site=custom_admin_site)
class RealEstateDeliveryRecipientAdmin(admin.ModelAdmin):
    change_form_template = "admin/realestate/delivery_recipient/change_form.html"
    list_display = ("display_name", "email", "role", "delivery", "revoked_at")
    list_filter = ("role", "revoked_at")
    search_fields = ("display_name", "email", "public_id")
    autocomplete_fields = ("delivery",)
    readonly_fields = (
        "public_id",
        "token_salt",
        "token_version",
        "token_created_at",
        "token_rotated_at",
        "revoked_at",
        "revoked_by",
        "revocation_reason",
        "first_accessed_at",
        "last_accessed_at",
        "first_download_url_issued_at",
        "created_at",
        "updated_at",
    )

    def get_urls(self):
        return [
            path(
                "<path:object_id>/send/<slug:kind>/",
                self.admin_site.admin_view(self.send_view),
                name="realestate_realestatedeliveryrecipient_send",
            ),
            path(
                "<path:object_id>/rotate/",
                self.admin_site.admin_view(self.rotate_view),
                name="realestate_realestatedeliveryrecipient_rotate",
            ),
            path(
                "<path:object_id>/revoke/",
                self.admin_site.admin_view(self.revoke_view),
                name="realestate_realestatedeliveryrecipient_revoke",
            ),
        ] + super().get_urls()

    def send_view(self, request, object_id, kind):
        recipient = self.get_object(request, object_id)
        valid_kinds = {
            value for value, _label in RealEstateDeliveryEmailAttempt.Kind.choices
        }
        if (
            not recipient
            or not self.has_change_permission(request, recipient)
            or kind not in valid_kinds
        ):
            raise PermissionDenied
        idempotency_key = request.POST.get("idempotency_key") or uuid.uuid4().hex
        if request.method == "POST":
            attempt = send_delivery_recipient_email(
                recipient,
                kind=kind,
                idempotency_key=idempotency_key,
                actor=request.user,
            )
            level = (
                messages.SUCCESS
                if attempt.status == RealEstateDeliveryEmailAttempt.Status.SENT
                else messages.ERROR
            )
            self.message_user(
                request,
                (
                    "Portal delivery email sent."
                    if level == messages.SUCCESS
                    else "Portal delivery email was not sent; review the email attempt."
                ),
                level,
            )
            return HttpResponseRedirect(
                reverse(
                    "customadmin:realestate_realestatedeliveryrecipient_change",
                    args=(recipient.pk,),
                )
            )
        return TemplateResponse(
            request,
            "admin/realestate/delivery_recipient/confirm.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Send {kind.replace('_', ' ')} email",
                "message": (
                    "One private email will be sent to this recipient. The stable "
                    "fragment link is regenerated and is not stored in the audit trail."
                ),
                "recipient": recipient,
                "danger": False,
                "idempotency_key": idempotency_key,
            },
        )

    def rotate_view(self, request, object_id):
        recipient = self.get_object(request, object_id)
        if not recipient or not request.user.has_perm(
            "realestate.rotate_realestatedeliveryrecipient"
        ):
            raise PermissionDenied
        if request.method == "POST":
            rotate_recipient_secret(recipient, actor=request.user)
            self.message_user(
                request,
                "Recipient link rotated. Existing sessions and links are invalid.",
                messages.SUCCESS,
            )
            return HttpResponseRedirect(
                reverse(
                    "customadmin:realestate_realestatedeliveryrecipient_change",
                    args=(recipient.pk,),
                )
            )
        return TemplateResponse(
            request,
            "admin/realestate/delivery_recipient/confirm.html",
            {
                **self.admin_site.each_context(request),
                "title": "Rotate recipient link",
                "message": "The previous link and all current sessions will stop working.",
                "recipient": recipient,
                "danger": True,
            },
        )

    def revoke_view(self, request, object_id):
        recipient = self.get_object(request, object_id)
        if not recipient or not request.user.has_perm(
            "realestate.revoke_realestatedeliveryrecipient"
        ):
            raise PermissionDenied
        form = RequiredReasonForm(request.POST or None)
        if request.method == "POST" and form.is_valid():
            _recipient, changed = revoke_recipient_access(
                recipient,
                actor=request.user,
                reason=form.cleaned_data["reason"],
            )
            self.message_user(
                request,
                (
                    "Recipient access revoked."
                    if changed
                    else "Recipient access was already revoked."
                ),
                messages.SUCCESS if changed else messages.INFO,
            )
            return HttpResponseRedirect(
                reverse(
                    "customadmin:realestate_realestatedeliveryrecipient_change",
                    args=(recipient.pk,),
                )
            )
        return TemplateResponse(
            request,
            "admin/realestate/delivery_recipient/confirm.html",
            {
                **self.admin_site.each_context(request),
                "title": "Revoke recipient access",
                "message": "This recipient's link and sessions will stop working.",
                "recipient": recipient,
                "danger": True,
                "form": form,
            },
        )


@admin.register(RealEstateDeliverable, site=custom_admin_site)
class RealEstateDeliverableAdmin(admin.ModelAdmin):
    list_display = (
        "display_name",
        "delivery",
        "category",
        "version",
        "is_active",
        "file_size",
    )
    list_filter = ("category", "is_active")
    search_fields = ("display_name", "original_filename", "public_id")
    readonly_fields = (
        "public_id",
        "object_key",
        "file_size",
        "mime_type",
        "checksum_algorithm",
        "checksum_value",
        "version",
        "uploaded_by",
        "replaces",
        "replaced_at",
        "deleted_at",
        "created_at",
        "updated_at",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RealEstateDeliveryEmailAttempt, site=custom_admin_site)
class RealEstateDeliveryEmailAttemptAdmin(admin.ModelAdmin):
    list_display = ("recipient", "kind", "status", "attempted_at", "sent_at")
    list_filter = ("kind", "status")
    search_fields = ("recipient__email", "idempotency_key")
    readonly_fields = tuple(
        field.name for field in RealEstateDeliveryEmailAttempt._meta.fields
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RealEstateDeliveryAccessEvent, site=custom_admin_site)
class RealEstateDeliveryAccessEventAdmin(admin.ModelAdmin):
    list_display = ("event_type", "delivery", "recipient", "deliverable", "created_at")
    list_filter = ("event_type",)
    readonly_fields = tuple(
        field.name for field in RealEstateDeliveryAccessEvent._meta.fields
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RealEstateDeliveryUploadSession, site=custom_admin_site)
class RealEstateDeliveryUploadSessionAdmin(admin.ModelAdmin):
    list_display = (
        "original_filename",
        "delivery",
        "created_by",
        "status",
        "created_at",
    )
    list_filter = ("status", "category")
    readonly_fields = tuple(
        field.name for field in RealEstateDeliveryUploadSession._meta.fields
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
