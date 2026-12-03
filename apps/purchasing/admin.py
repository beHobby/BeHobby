from django import forms
from django.contrib import admin, messages
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse

from .brickstore import BrickStoreError, draft_purchase_from_bsx, parse_bsx
from .models import Purchase, PurchaseLine, Supplier, SupplierAlias
from .posting import PostingError, allocate_by_price, post_purchase
from django.utils.translation import gettext


class BrickStoreUploadForm(forms.Form):
    file = forms.FileField(label="BrickStore file (.bsx)")
    supplier = forms.CharField(max_length=200, required=False, help_text="New names are added as suppliers")
    purchase_date = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    description = forms.CharField(max_length=300, required=False)
    invoice_total = forms.DecimalField(
        required=False, max_digits=14, decimal_places=2,
        help_text="EUR excl. VAT. Leave empty if the file has a cost per piece.",
    )


class PurchaseLineInline(admin.TabularInline):
    model = PurchaseLine
    fields = ("item", "color", "condition", "completeness", "quantity", "unit_cost", "sell_price",
              "location_code", "included", "note")
    raw_id_fields = ("item",)
    autocomplete_fields = ()
    extra = 0

    def has_change_permission(self, request, obj=None):
        return obj is None or obj.status == Purchase.Status.DRAFT

    has_add_permission = has_delete_permission = has_change_permission


@admin.register(Purchase)
class PurchaseAdmin(admin.ModelAdmin):
    list_display = ("number", "description", "supplier", "status", "purchase_date", "invoice_total", "is_correction",
                    "archived_at")
    list_filter = ("status", "is_correction")
    search_fields = ("description", "supplier__name")
    inlines = [PurchaseLineInline]
    actions = ["post_selected", "allocate_selected"]
    change_list_template = "admin/purchasing/purchase/change_list.html"

    def get_urls(self):
        return [path("import-brickstore/", self.admin_site.admin_view(self.import_brickstore),
                     name="purchasing_purchase_import_brickstore")] + super().get_urls()

    def import_brickstore(self, request):
        form = BrickStoreUploadForm(request.POST or None, request.FILES or None)
        if request.method == "POST" and form.is_valid():
            try:
                rows = parse_bsx(form.cleaned_data["file"].read())
                purchase = draft_purchase_from_bsx(
                    rows, supplier_name=form.cleaned_data["supplier"] or "",
                    purchase_date=form.cleaned_data["purchase_date"],
                    description=form.cleaned_data["description"] or form.cleaned_data["file"].name,
                    invoice_total=form.cleaned_data["invoice_total"],
                )
            except BrickStoreError as exc:
                form.add_error("file", str(exc))
            else:
                units = sum(r.quantity for r in rows)
                messages.success(request, gettext("Draft purchase #{number}: {len} lines, {units:,} pieces. Check it, then use 'Post' to put it in stock.").format(number=purchase.number, len=len(rows), units=units))
                return redirect(reverse("admin:purchasing_purchase_change", args=[purchase.pk]))
        context = {**self.admin_site.each_context(request), "form": form, "title": "Add stock from BrickStore",
                   "opts": self.model._meta}
        return TemplateResponse(request, "admin/purchasing/purchase/import_brickstore.html", context)

    @admin.action(description="Spread the invoice total over the lines by selling price")
    def allocate_selected(self, request, queryset):
        for purchase in queryset:
            try:
                allocate_by_price(purchase)
                self.message_user(request, f"#{purchase.number}: invoice spread over the lines")
            except PostingError as exc:
                self.message_user(request, f"#{purchase.number}: {exc}", messages.ERROR)

    @admin.action(description="Post: put these purchases in stock")
    def post_selected(self, request, queryset):
        for purchase in queryset:
            try:
                lots = post_purchase(purchase, user=request.user)
                self.message_user(request, f"#{purchase.number} posted: {len(lots)} lots received")
            except PostingError as exc:
                self.message_user(request, f"#{purchase.number}: {exc}", messages.ERROR)


admin.site.register(Supplier)
admin.site.register(SupplierAlias)
