from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, DecimalField, F, Q, Sum
from django.db.models.functions import TruncDate
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import mixins, permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import *
from .serializers import *


ORDER_ITEM_STATUS_TRANSITIONS = {
    OrderItem.Status.PENDING: {OrderItem.Status.CONFIRMED, OrderItem.Status.CANCELLED},
    OrderItem.Status.CONFIRMED: {OrderItem.Status.SHIPPED, OrderItem.Status.CANCELLED},
    OrderItem.Status.SHIPPED: {OrderItem.Status.DELIVERED},
    OrderItem.Status.DELIVERED: set(),
    OrderItem.Status.CANCELLED: set(),
}


class IsAdmin(permissions.BasePermission):
    def has_permission(self, request, view):
        return is_admin(request.user)


class IsAdminOrReadOnly(permissions.BasePermission):
    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return True
        return is_admin(request.user)


def revenue(queryset):
    result = queryset.aggregate(
        total=Sum(
            F("unit_price") * F("quantity"),
            output_field=DecimalField(max_digits=18, decimal_places=2),
        )
    )["total"]
    return str(result or Decimal("0.00"))


def is_available_product(product):
    return product.is_active and product.shop.status == Shop.Status.APPROVED


class UserViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = UserSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if is_admin(self.request.user):
            return User.objects.all()
        return User.objects.filter(pk=self.request.user.pk)

    @action(detail=False, methods=["post"], permission_classes=[permissions.AllowAny])
    def register(self, request):
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        return Response(UserSerializer(user).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=["get"])
    def me(self, request):
        return Response(UserSerializer(request.user).data)

    @action(detail=False, methods=["post"])
    def become_seller(self, request):
        """Let a registered customer open a shop without admin shell access."""
        user = request.user
        if user.role == User.Role.ADMIN:
            return Response(UserSerializer(user).data)
        if user.role != User.Role.OWNER:
            user.role = User.Role.OWNER
            user.save(update_fields=["role"])
        return Response(UserSerializer(user).data)

    @action(detail=True, methods=["patch"], permission_classes=[IsAdmin], url_path="role")
    def change_role(self, request, pk=None):
        user = self.get_object()
        serializer = RoleSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        if user.is_superuser:
            raise ValidationError("The superuser role cannot be changed.")

        user.role = serializer.validated_data["role"]
        user.save(update_fields=["role"])
        return Response(UserSerializer(user).data)


class ShopViewSet(viewsets.ModelViewSet):
    serializer_class = ShopSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_queryset(self):
        queryset = Shop.objects.select_related("owner")
        user = self.request.user

        if is_admin(user):
            return queryset

        if user.is_authenticated:
            return queryset.filter(Q(status=Shop.Status.APPROVED) | Q(owner=user)).distinct()

        return queryset.filter(status=Shop.Status.APPROVED)

    def perform_create(self, serializer):
        user = self.request.user

        if not is_admin(user) and user.role != User.Role.OWNER:
            raise PermissionDenied("Only a shop owner can create a shop.")

        serializer.save(owner=user)

    def _ensure_owner(self, shop):
        user = self.request.user
        if not is_admin(user) and shop.owner_id != user.id:
            raise PermissionDenied("You do not own this shop.")

    def perform_update(self, serializer):
        self._ensure_owner(self.get_object())
        serializer.save()

    def perform_destroy(self, instance):
        self._ensure_owner(instance)

        if instance.products.exists():
            raise ValidationError("A shop with products cannot be deleted.")

        instance.delete()

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    def approve(self, request, pk=None):
        shop = self.get_object()
        shop.status = Shop.Status.APPROVED
        shop.save(update_fields=["status"])
        return Response(ShopSerializer(shop).data)

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    def reject(self, request, pk=None):
        shop = self.get_object()
        shop.status = Shop.Status.REJECTED
        shop.save(update_fields=["status"])
        return Response(ShopSerializer(shop).data)

    def _get_owned_shop(self):
        shop = self.get_object()
        self._ensure_owner(shop)
        return shop

    @action(detail=True, methods=["get"], permission_classes=[permissions.IsAuthenticated])
    def dashboard(self, request, pk=None):
        shop = self._get_owned_shop()
        orders = OrderItem.objects.filter(shop=shop)
        products = Product.objects.filter(shop=shop)

        return Response(
            {
                "shop": shop.name,
                "total_products": products.count(),
                "total_stock": products.aggregate(value=Sum("stock"))["value"] or 0,
                "total_orders": orders.values("order_id").distinct().count(),
                "total_revenue": revenue(orders.filter(status=OrderItem.Status.DELIVERED)),
                "low_stock_count": products.filter(stock__lte=5, is_active=True).count(),
            }
        )

    @action(
        detail=True,
        methods=["get"],
        permission_classes=[permissions.IsAuthenticated],
        url_path="sales",
    )
    def sales(self, request, pk=None):
        shop = self._get_owned_shop()

        try:
            days = int(request.query_params.get("days", 7))
        except ValueError:
            raise ValidationError("days must be a number.")

        if not 1 <= days <= 365:
            raise ValidationError("days must be between 1 and 365.")

        start = timezone.now() - timedelta(days=days)

        sales = (
            OrderItem.objects.filter(
                shop=shop,
                status=OrderItem.Status.DELIVERED,
                updated_at__gte=start,
            )
            .annotate(day=TruncDate("updated_at"))
            .values("day")
            .annotate(
                amount=Sum(
                    F("unit_price") * F("quantity"),
                    output_field=DecimalField(max_digits=18, decimal_places=2),
                )
            )
            .order_by("day")
        )

        return Response([{"day": row["day"], "revenue": str(row["amount"])} for row in sales])

    @action(
        detail=True,
        methods=["get"],
        permission_classes=[permissions.IsAuthenticated],
        url_path="top-products",
    )
    def top_products(self, request, pk=None):
        shop = self._get_owned_shop()

        rows = (
            OrderItem.objects.filter(shop=shop, status=OrderItem.Status.DELIVERED)
            .values("product_id", product_name=F("product__name"))
            .annotate(
                sold=Sum("quantity"),
                income=Sum(
                    F("unit_price") * F("quantity"),
                    output_field=DecimalField(max_digits=18, decimal_places=2),
                ),
            )
            .order_by("-sold")[:10]
        )

        return Response([{**row, "income": str(row["income"])} for row in rows])

    @action(
        detail=True,
        methods=["get"],
        permission_classes=[permissions.IsAuthenticated],
        url_path="low-stock",
    )
    def low_stock(self, request, pk=None):
        shop = self._get_owned_shop()
        products = Product.objects.filter(shop=shop, is_active=True, stock__lte=5).order_by("stock")
        return Response(ProductSerializer(products, many=True).data)

    @action(
        detail=True,
        methods=["get"],
        permission_classes=[permissions.IsAuthenticated],
        url_path="order-stats",
    )
    def order_stats(self, request, pk=None):
        shop = self._get_owned_shop()
        rows = (
            OrderItem.objects.filter(shop=shop)
            .values("status")
            .annotate(total=Count("id"))
            .order_by("status")
        )
        return Response(list(rows))

    @action(
        detail=True,
        methods=["get"],
        permission_classes=[permissions.IsAuthenticated],
        url_path="product-stats",
    )
    def product_stats(self, request, pk=None):
        shop = self._get_owned_shop()
        products = Product.objects.filter(shop=shop)

        return Response(
            {
                "total": products.count(),
                "active": products.filter(is_active=True).count(),
                "inactive": products.filter(is_active=False).count(),
                "out_of_stock": products.filter(stock=0).count(),
                "stock_units": products.aggregate(total=Sum("stock"))["total"] or 0,
            }
        )


class CategoryViewSet(viewsets.ModelViewSet):
    queryset = Category.objects.all().order_by("name")
    serializer_class = CategorySerializer
    permission_classes = [IsAdminOrReadOnly]


class ProductViewSet(viewsets.ModelViewSet):
    serializer_class = ProductSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ["shop", "category", "is_active"]
    search_fields = ["name", "description"]
    ordering_fields = ["price", "created_at", "name"]
    ordering = ["-created_at"]

    def get_queryset(self):
        queryset = Product.objects.select_related("shop", "category").prefetch_related("images")
        user = self.request.user

        if is_admin(user):
            return queryset

        public = Q(is_active=True, shop__status=Shop.Status.APPROVED)

        if user.is_authenticated:
            return queryset.filter(public | Q(shop__owner=user)).distinct()

        return queryset.filter(public)

    def _ensure_product_owner(self, product):
        user = self.request.user

        if is_admin(user):
            return

        if user.role != User.Role.OWNER or product.shop.owner_id != user.id:
            raise PermissionDenied("You do not own this product.")

    def perform_update(self, serializer):
        self._ensure_product_owner(self.get_object())
        serializer.save()

    def perform_destroy(self, instance):
        self._ensure_product_owner(instance)

        if instance.order_items.exists():
            raise ValidationError(
                "This product is included in orders. Set is_active to false instead of deleting it."
            )

        instance.delete()

    @action(detail=True, methods=["post"])
    def images(self, request, pk=None):
        product = self.get_object()
        self._ensure_product_owner(product)

        serializer = ProductImageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(product=product)

        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["delete"], url_path=r"images/(?P<image_id>\d+)")
    def delete_image(self, request, pk=None, image_id=None):
        product = self.get_object()
        self._ensure_product_owner(product)

        image = get_object_or_404(ProductImage, pk=image_id, product=product)
        image.delete()

        return Response(status=status.HTTP_204_NO_CONTENT)


class CartViewSet(viewsets.ViewSet):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = CartSerializer

    def list(self, request):
        cart, _ = Cart.objects.get_or_create(user=request.user)
        return Response(CartSerializer(cart, context={"request": request}).data)

    @action(detail=False, methods=["delete"])
    def clear(self, request):
        CartItem.objects.filter(cart__user=request.user).delete()
        return Response({"message": "Cart cleared."})


class CartItemViewSet(viewsets.ModelViewSet):
    queryset = CartItem.objects.none()
    serializer_class = CartItemSerializer
    permission_classes = [permissions.IsAuthenticated]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False) or not self.request.user.is_authenticated:
            return CartItem.objects.none()
        return (
            CartItem.objects.filter(cart__user=self.request.user)
            .select_related("product", "product__shop")
        )

    def perform_create(self, serializer):
        cart, _ = Cart.objects.get_or_create(user=self.request.user)
        serializer.save(cart=cart)

class AddressViewSet(viewsets.ModelViewSet):
    queryset = Address.objects.none()
    serializer_class = AddressSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False) or not self.request.user.is_authenticated:
            return Address.objects.none()
        return Address.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class OrderViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = Order.objects.none()
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_serializer_class(self):
        if self.action == "create":
            return OrderCreateSerializer
        if self.action == "item_status":
            return OrderItemStatusSerializer
        return OrderSerializer

    def get_queryset(self):
        user = self.request.user
        if getattr(self, "swagger_fake_view", False) or not user.is_authenticated:
            return Order.objects.none()
        queryset = Order.objects.select_related("customer").prefetch_related("items", "items__shop")

        if is_admin(user):
            return queryset

        if user.role == User.Role.OWNER:
            return queryset.filter(Q(customer=user) | Q(items__shop__owner=user)).distinct()

        return queryset.filter(customer=user)

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        address = serializer.validated_data["address_id"]
        cart, _ = Cart.objects.select_for_update().get_or_create(user=request.user)
        cart_items = list(
            CartItem.objects.select_for_update().filter(cart=cart).order_by("product_id")
        )

        if not cart_items:
            raise ValidationError("The cart is empty.")

        product_ids = [item.product_id for item in cart_items]

        products = {
            product.id: product
            for product in (
                Product.objects.select_for_update()
                .select_related("shop")
                .filter(id__in=product_ids)
                .order_by("id")
            )
        }

        total = Decimal("0.00")

        for item in cart_items:
            product = products.get(item.product_id)

            if product is None:
                raise ValidationError("Product not found.")

            if not is_available_product(product):
                raise ValidationError(f"Product {product.name} is unavailable.")

            if item.quantity > product.stock:
                raise ValidationError(f"Insufficient stock for {product.name}.")

            total += product.price * item.quantity

        order = Order.objects.create(
            customer=request.user,
            address=address,
            total_price=total,
        )

        for item in cart_items:
            product = products[item.product_id]

            OrderItem.objects.create(
                order=order,
                shop=product.shop,
                product=product,
                quantity=item.quantity,
                unit_price=product.price,
            )

            product.stock -= item.quantity
            product.save(update_fields=["stock"])

        CartItem.objects.filter(cart=cart).delete()

        return Response(
            OrderSerializer(order, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        with transaction.atomic():
            order = self.get_object()

            if order.customer_id != request.user.id:
                raise PermissionDenied("You cannot cancel another user's order.")

            items = list(
                OrderItem.objects.select_for_update().filter(order=order).order_by("product_id")
            )

            if any(item.status != OrderItem.Status.PENDING for item in items):
                raise ValidationError("An order can only be cancelled while all items are pending.")

            for item in items:
                Product.objects.filter(pk=item.product_id).update(stock=F("stock") + item.quantity)
                item.status = OrderItem.Status.CANCELLED
                item.save(update_fields=["status", "updated_at"])

        return Response({"message": "Order cancelled."})

    @action(detail=True, methods=["patch"], url_path=r"items/(?P<item_id>\d+)/status")
    def item_status(self, request, pk=None, item_id=None):
        serializer = OrderItemStatusSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_status = serializer.validated_data["status"]

        with transaction.atomic():
            order = self.get_object()
            item = get_object_or_404(OrderItem.objects.select_for_update(), pk=item_id, order=order)

            if not is_admin(request.user):
                if request.user.role != User.Role.OWNER or item.shop.owner_id != request.user.id:
                    raise PermissionDenied("You do not own this shop.")

            if new_status not in ORDER_ITEM_STATUS_TRANSITIONS[item.status]:
                raise ValidationError("Invalid status transition.")

            if new_status == OrderItem.Status.CANCELLED:
                Product.objects.filter(pk=item.product_id).update(stock=F("stock") + item.quantity)

            item.status = new_status
            item.save(update_fields=["status", "updated_at"])

        return Response(OrderItemSerializer(item).data)


class AdminDashboardView(APIView):
    permission_classes = [IsAdmin]

    @swagger_auto_schema(responses={200: openapi.Schema(type=openapi.TYPE_OBJECT)})
    def get(self, request):
        completed = OrderItem.objects.filter(status=OrderItem.Status.DELIVERED)

        return Response({
            "total_users": User.objects.count(),
            "total_shops": Shop.objects.count(),
            "approved_shops": Shop.objects.filter(status=Shop.Status.APPROVED).count(),
            "total_products": Product.objects.count(),
            "total_orders": Order.objects.count(),
            "completed_order_items": completed.count(),
            "total_revenue": revenue(completed),
        })
