# user_models.py - Updated with package selection
from django.db import models
from django.utils import timezone
from decimal import Decimal
import uuid
from decouple import config
from service_app.models import (
    Service,
    Package,
    Location,
    Question,
    QuestionOption,
    SubQuestion,
    GlobalSizePackage,
    AddOnService,
    Coupon,
    ServiceBundle,
)


class CustomerSubmissionQuerySet(models.QuerySet):
    def active(self):
        return self.filter(is_deleted=False)

    def deleted_only(self):
        return self.filter(is_deleted=True)


class CustomerSubmissionManager(models.Manager):
    """Default manager: excludes soft-deleted submissions."""

    def get_queryset(self):
        return CustomerSubmissionQuerySet(self.model, using=self._db).filter(is_deleted=False)


class CustomerSubmissionAllObjectsManager(models.Manager):
    """Unfiltered manager for admin / internal use."""

    def get_queryset(self):
        return CustomerSubmissionQuerySet(self.model, using=self._db)


class CustomerSubmission(models.Model):
    """Main customer submission model (revamped)"""
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('submitted', 'Submitted'),
        ('packages_selected', 'Packages Selected'),
        ('approved', 'Approved'),
        ('declined', 'Declined'),
        ('expired', 'Expired'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # Customer Information
    first_name = models.CharField(max_length=100, null=True, blank=True)
    last_name = models.CharField(max_length=100, null=True, blank=True)
    company_name = models.CharField(max_length=255, null=True, blank=True)
    customer_email = models.EmailField(null=True, blank=True)
    customer_phone = models.CharField(max_length=20,null=True, blank=True)
    postal_code = models.CharField(max_length=20, null=True, blank=True)
    ghl_contact_id = models.CharField(max_length=100, null=True, blank=True)
    declined_at = models.DateTimeField(null=True, blank=True)
    quote_url = models.TextField(null=True, blank=True)


    allow_sms = models.BooleanField(default=False,null=True, blank=True)
    allow_email = models.BooleanField(default=True,null=True, blank=True)

    # Address info
    street_address = models.TextField(null=True, blank=True)
    location = models.ForeignKey(Location, on_delete=models.SET_NULL, null=True, blank=True)

    # Discovery
    heard_about_us = models.CharField(max_length=255, null=True, blank=True)

    # Property info
    PROPERTY_TYPE_CHOICES = [
        ("residential", "Residential"),
        ("commercial", "Commercial"),
    ]
    property_type = models.CharField(max_length=20, choices=PROPERTY_TYPE_CHOICES, null=True, blank=True)
    property_name = models.CharField(max_length=255, null=True, blank=True)  # only for commercial

    num_floors = models.CharField(max_length=50, null=True, blank=True)  # e.g., "1 story", "2 story"
    is_previous_customer = models.BooleanField(default=False,null=True, blank=True)

    # Size info
    size_range = models.ForeignKey(GlobalSizePackage, on_delete=models.SET_NULL, null=True, blank=True)
    actual_sqft = models.PositiveIntegerField(null=True, blank=True)

    # Submission details

    selected_services = models.ManyToManyField(Service, through="CustomerServiceSelection")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="draft")
    is_bid_in_person = models.BooleanField(default=False)
    # Pricing
    total_base_price = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    total_adjustments = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    total_surcharges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    quote_surcharge_applicable = models.BooleanField(default=False)
    final_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))

    additional_data = models.JSONField(default=dict, null=True, blank=True)


    last_edited_at = models.DateTimeField(null=True, blank=True)
    edited_by = models.CharField(max_length=100, null=True, blank=True)  # Store admin username/email
    edit_count = models.PositiveIntegerField(default=0)
    original_final_total = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    
    # Store edit history
    edit_history = models.JSONField(default=list, blank=True)

    # # addons = models.ManyToManyField(AddOnService, blank=True, related_name="submissions")
    # old_addons = models.ManyToManyField(
    #     AddOnService,
    #     blank=True,
    #     related_name="old_submissions"
    # )

    # # ✅ New through model relationship
    addons = models.ManyToManyField(
        AddOnService,
        through="SubmissionAddOn",
        related_name="submissions",
        blank=True
    )
    total_addons_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))

    applied_coupon = models.ForeignKey(
        Coupon,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="submissions"
    )
    is_coupon_applied = models.BooleanField(default=False)
    discounted_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))

    applied_bundle = models.ForeignKey(
        ServiceBundle,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='submissions',
    )
    is_bundle_applied = models.BooleanField(default=False)
    bundle_discount_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))

    is_on_the_go = models.BooleanField(default=False)

    # Soft delete (admin-only; records kept for audit / reporting recovery)
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    deleted_by = models.CharField(max_length=100, null=True, blank=True)

    # Admin notes
    bid_notes_private = models.TextField(null=True, blank=True, help_text="Private notes visible only to admins")
    bid_notes_public = models.TextField(null=True, blank=True, help_text="Public notes visible to customers")

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    objects = CustomerSubmissionManager()
    all_objects = CustomerSubmissionAllObjectsManager()

    class Meta:
        db_table = "customer_submissions"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.first_name} {self.last_name} - {self.customer_email}"

    def soft_delete(self, deleted_by=None):
        """Mark submission deleted without removing related rows from the database."""
        if self.is_deleted:
            return False
        self.is_deleted = True
        self.deleted_at = timezone.now()
        self.deleted_by = (deleted_by or "").strip() or None
        self.save(update_fields=["is_deleted", "deleted_at", "deleted_by", "updated_at"])
        return True

    def _build_quote_url(self):
        public_quote_base_url = config(
            "QUOTE_PUBLIC_BASE_URL",
            default="https://site.cleanonthego.com",
        ).rstrip("/")
        return f"{public_quote_base_url}/booking?submission_id={self.id}"

    def save(self, *args, **kwargs):
        # Always persist quote_url as booking URL + submission ID, independent of status.
        self.quote_url = self._build_quote_url()
        super().save(*args, **kwargs)


class SubmissionImage(models.Model):
    """Images attached to a quote (submission), stored in GHL media; we store url and file_id."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    submission = models.ForeignKey(
        CustomerSubmission,
        on_delete=models.CASCADE,
        related_name="images"
    )
    url = models.URLField(max_length=1000, help_text="Public URL of the image (from GHL media storage)")
    file_id = models.CharField(max_length=100, help_text="GHL media file ID, used for delete API")
    trace_id = models.CharField(max_length=100, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "submission_images"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Image {self.file_id} for submission {self.submission_id}"


class CustomerAvailability(models.Model):
    """Availability slots linked to a customer submission"""
    TIME_CHOICES = [
        ("Morning", "Morning"),
        ("Afternoon", "Afternoon"),
        ("Evening", "Evening"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    submission = models.ForeignKey(CustomerSubmission, related_name="availabilities", on_delete=models.CASCADE)
    date = models.DateField()
    time = models.CharField(max_length=20, choices=TIME_CHOICES)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "customer_availabilities"
        unique_together = ("submission", "date", "time")
        ordering = ["date"]

    def __str__(self):
        return f"{self.date} - {self.time}"
    



class SubmissionAddOn(models.Model):
    submission = models.ForeignKey(
        CustomerSubmission,
        on_delete=models.CASCADE,
        related_name="submission_addons"
    )
    addon = models.ForeignKey(
        AddOnService,
        on_delete=models.CASCADE,
        related_name="addon_submissions"
    )
    quantity = models.PositiveIntegerField(default=1)
    subtotal = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        unique_together = ("submission", "addon")

    def save(self, *args, **kwargs):
        self.subtotal = self.addon.base_price * self.quantity
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.addon.name} x {self.quantity} ({self.submission.id})"


class CustomerServiceSelection(models.Model):
    """Through model for customer service selections"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    submission = models.ForeignKey(CustomerSubmission, on_delete=models.CASCADE)
    service = models.ForeignKey(Service, on_delete=models.CASCADE)
    
    # Selected package (set after user chooses)
    selected_package = models.ForeignKey(Package, on_delete=models.SET_NULL, null=True, blank=True)
    
    # Service-level pricing summary
    question_adjustments = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    surcharge_applicable = models.BooleanField(default=False)
    surcharge_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    
    # Final pricing (calculated after package selection)
    final_base_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    final_sqft_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    final_total_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = 'customer_service_selections'
        unique_together = ['submission', 'service']

# Keep all other models the same...
class CustomerQuestionResponse(models.Model):
    """Customer responses to questions"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    service_selection = models.ForeignKey(CustomerServiceSelection, related_name='question_responses', on_delete=models.CASCADE)
    question = models.ForeignKey(Question, on_delete=models.CASCADE)
    
    # Response data based on question type
    yes_no_answer = models.BooleanField(null=True, blank=True)
    text_answer = models.TextField(null=True, blank=True)
    
    # Pricing impact
    price_adjustment = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = 'customer_question_responses'
        unique_together = ['service_selection', 'question']

class CustomerOptionResponse(models.Model):
    """Customer responses to question options"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    question_response = models.ForeignKey(CustomerQuestionResponse, related_name='option_responses', on_delete=models.CASCADE)
    option = models.ForeignKey(QuestionOption, on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField(default=1)
    
    # Pricing impact
    price_adjustment = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = 'customer_option_responses'

class CustomerSubQuestionResponse(models.Model):
    """Customer responses to sub-questions"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    question_response = models.ForeignKey(CustomerQuestionResponse, related_name='sub_question_responses', on_delete=models.CASCADE)
    sub_question = models.ForeignKey(SubQuestion, on_delete=models.CASCADE)
    answer = models.BooleanField()
    
    # Pricing impact
    price_adjustment = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = 'customer_sub_question_responses'

class CustomerMeasurementResponse(models.Model):
    """Customer responses to measurement questions (length × width × quantity)"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    question_response = models.ForeignKey(CustomerQuestionResponse, related_name='measurement_responses', on_delete=models.CASCADE)
    option = models.ForeignKey(QuestionOption, on_delete=models.CASCADE, help_text="The rug type or measurement label")
    length = models.DecimalField(max_digits=10, decimal_places=2, help_text="Length measurement")
    width = models.DecimalField(max_digits=10, decimal_places=2, help_text="Width measurement")
    quantity = models.PositiveIntegerField(default=1, help_text="Quantity for this measurement row")
    
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = 'customer_measurement_responses'
    
    def __str__(self):
        return f"{self.option.option_text} - {self.length}×{self.width}×{self.quantity}"

class CustomerPackageQuote(models.Model):
    """Package quotes for customer (all available packages)"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    service_selection = models.ForeignKey(CustomerServiceSelection, related_name='package_quotes', on_delete=models.CASCADE)
    package = models.ForeignKey(Package, on_delete=models.CASCADE)
    
    # Pricing breakdown
    base_price = models.DecimalField(max_digits=10, decimal_places=2)
    sqft_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    question_adjustments = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    measurement_total = models.DecimalField(
        max_digits=10, 
        decimal_places=2, 
        default=Decimal('0.00'),
        help_text="Total from measurement question (replaces base_price if higher)"
    )
    surcharge_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    total_price = models.DecimalField(max_digits=10, decimal_places=2)
    
    # Admin price override (per package)
    admin_override_price = models.DecimalField(
        max_digits=10, 
        decimal_places=2, 
        null=True, 
        blank=True,
        help_text="Admin override price for this specific package. If set, this will be used instead of calculated total_price"
    )
    admin_override_set_at = models.DateTimeField(null=True, blank=True)
    admin_override_set_by = models.CharField(max_length=100, null=True, blank=True)

    # Package price recalculated with the service's recurring answer overrides.
    # Display only (recurring price range); null when the service has it disabled.
    recurring_base_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    # Features breakdown
    included_features = models.JSONField(default=list)  # List of included feature IDs
    excluded_features = models.JSONField(default=list)  # List of excluded feature IDs
    
    # Selection status
    is_selected = models.BooleanField(default=False)
    
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = 'customer_package_quotes'
        unique_together = ['service_selection', 'package']
    
    @property
    def effective_total_price(self):
        """Returns admin override price if set, otherwise calculated total_price"""
        return self.admin_override_price if self.admin_override_price is not None else self.total_price

    @property
    def recurring_price_range(self):
        """(min, max) recurring price, or None when not available.

        Display only. If an admin overrode this package's price, the same
        dollar difference is carried over to the recurring base.
        """
        if self.recurring_base_price is None:
            return None
        settings = getattr(self.package.service, 'settings', None)
        if not settings or not settings.show_recurring_price_range:
            return None

        base = self.recurring_base_price
        if self.admin_override_price is not None:
            base += self.admin_override_price - self.total_price
        if base <= 0:
            return None

        def _discounted(percent):
            return (base * (Decimal('100') - percent) / Decimal('100')).quantize(Decimal('0.01'))

        low = _discounted(settings.recurring_min_discount_percent)
        high = _discounted(settings.recurring_max_discount_percent)
        return (min(low, high), max(low, high))
