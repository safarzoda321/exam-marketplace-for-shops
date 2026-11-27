from rest_framework import serializers
from .models import User, Shop, Category, Product, ProductImage, Cart, CartItem, Order, OrderItem, Address
from decimal import Decimal
from django.contrib.auth.password_validation import validate_password
from drf_yasg.utils import swagger_serializer_method


def is_admin(user):
    return user.is_authenticated and (user.is_superuser or user.is_staff or user.role == User.Role.ADMIN)


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "username", "email", "phone", "role"]
        read_only_fields = fields


class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True)

    class Meta:
        model = User
        fields = ["id", "username", "email", "phone", "password"]

    def validate_password(self, value):
        validate_password(value)
        return value

    def create(self, validated_data):
        return User.objects.create_user(**validated_data)


class RoleSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=User.Role.choices)


class ShopSerializer(serializers.ModelSerializer):
    owner_username = serializers.CharField(source="owner.username", read_only=True)

    class Meta:
        model = Shop
        fields = ["id", "owner", "owner_username", "name", "description", "city", "phone", "logo_url", "status", "created_at"]
        read_only_fields = ["id", "owner", "status", "created_at"]


class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ["id", "name", "slug"]


class ProductImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductImage
        fields = ["id", "image"]


class ProductSerializer(serializers.ModelSerializer):
    images = ProductImageSerializer(many=True, read_only=True)

    class Meta:
        model = Product
        fields = ["id", "shop", "category", "name", "description", "price", "stock", "is_active", "images", "created_at"]
        read_only_fields = ["id", "created_at"]

    def validate_price(self, value):
        if value <= 0:
            raise serializers.ValidationError("Price must be greater than zero.")
        return value

    def validate(self, attrs):
        request = self.context["request"]
        user = request.user
        shop = attrs.get("shop", self.instance.shop if self.instance else None)

        if not shop:
            raise serializers.ValidationError({"shop": "Select a shop."})

        if not is_admin(user):
            if user.role != User.Role.OWNER:
                raise serializers.ValidationError("Only a shop owner can manage products.")
            if shop.owner_id != user.id:
                raise serializers.ValidationError("You do not own this shop.")
            if shop.status != Shop.Status.APPROVED:
                raise serializers.ValidationError("The shop has not been approved yet.")

        return attrs


class CartItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="product.name", read_only=True)
    price = serializers.DecimalField(source="product.price", max_digits=12, decimal_places=2, read_only=True)
    subtotal = serializers.SerializerMethodField()

    class Meta:
        model = CartItem
        fields = ["id", "product", "product_name", "price", "quantity", "subtotal"]
        read_only_fields = ["id"]

    @swagger_serializer_method(serializer_or_field=serializers.CharField())
    def get_subtotal(self, obj) -> str:
        return str(obj.product.price * obj.quantity)

    def validate(self, attrs):
        request = self.context["request"]
        product = attrs.get("product", self.instance.product if self.instance else None)

        if product is None:
            raise serializers.ValidationError({"product": "Select a product."})

        if self.instance and "product" in attrs:
            if product.id != self.instance.product_id:
                raise serializers.ValidationError("The product cannot be changed.")

        if not product.is_active or product.shop.status != Shop.Status.APPROVED:
            raise serializers.ValidationError("This product is currently unavailable.")

        quantity = attrs.get("quantity", self.instance.quantity if self.instance else 1)

        if quantity < 1 or quantity > product.stock:
            raise serializers.ValidationError("Invalid quantity or insufficient stock.")

        if self.instance is None:
            if CartItem.objects.filter(cart__user=request.user, product=product).exists():
                raise serializers.ValidationError("This product is already in the cart. Use PATCH to update its quantity.")

        return attrs


class CartSerializer(serializers.ModelSerializer):
    items = CartItemSerializer(many=True, read_only=True)
    total = serializers.SerializerMethodField()

    class Meta:
        model = Cart
        fields = ["id", "items", "total"]

    @swagger_serializer_method(serializer_or_field=serializers.CharField())
    def get_total(self, obj) -> str:
        amount = sum(
            (item.product.price * item.quantity for item in obj.items.select_related("product")),
            Decimal("0.00"),
        )
        return str(amount)


class AddressSerializer(serializers.ModelSerializer):
    class Meta:
        model = Address
        fields = ["id", "user", "full_name", "phone", "city", "street", "house", "details"]
        read_only_fields = ["id", "user"]


class OrderCreateSerializer(serializers.Serializer):
    address_id = serializers.PrimaryKeyRelatedField(queryset=Address.objects.all())

    def validate_address_id(self, address):
        if address.user_id != self.context["request"].user.id:
            raise serializers.ValidationError("You do not own this address.")
        return address


class OrderItemSerializer(serializers.ModelSerializer):
    subtotal = serializers.SerializerMethodField()

    class Meta:
        model = OrderItem
        fields = ["id", "shop", "product", "quantity", "unit_price", "subtotal", "status", "updated_at"]
        read_only_fields = fields

    @swagger_serializer_method(serializer_or_field=serializers.CharField())
    def get_subtotal(self, obj) -> str:
        return str(obj.unit_price * obj.quantity)


class OrderItemStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=OrderItem.Status.choices)


class OrderSerializer(serializers.ModelSerializer):
    customer_username = serializers.CharField(source="customer.username", read_only=True)
    items = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()
    total_price = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = ["id", "customer", "customer_username", "total_price", "status", "items", "created_at"]
        read_only_fields = fields

    def visible_items(self, obj):
        request = self.context.get("request")
        items = obj.items.all()

        if request:
            user = request.user
            if user.role == User.Role.OWNER and not is_admin(user) and obj.customer_id != user.id:
                items = items.filter(shop__owner=user)

        return items

    @swagger_serializer_method(serializer_or_field=OrderItemSerializer(many=True))
    def get_items(self, obj) -> list:
        return OrderItemSerializer(self.visible_items(obj), many=True).data

    @swagger_serializer_method(serializer_or_field=serializers.CharField())
    def get_total_price(self, obj) -> str:
        items = self.visible_items(obj)
        return str(sum((item.unit_price * item.quantity for item in items), Decimal("0.00")))

    @swagger_serializer_method(serializer_or_field=serializers.CharField())
    def get_status(self, obj) -> str:
        statuses = {item.status for item in self.visible_items(obj)}

        if not statuses:
            return "empty"
        if statuses == {OrderItem.Status.DELIVERED}:
            return "delivered"
        if statuses == {OrderItem.Status.CANCELLED}:
            return "cancelled"
        if OrderItem.Status.DELIVERED in statuses:
            return "partially_delivered"
        if OrderItem.Status.SHIPPED in statuses:
            return "shipped"
        if OrderItem.Status.CONFIRMED in statuses:
            return "confirmed"
        if OrderItem.Status.CANCELLED in statuses:
            return "partially_cancelled"
        return "pending"
