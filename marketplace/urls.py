from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import *
router = DefaultRouter()

router.register("users", UserViewSet, basename="users")
router.register("shops", ShopViewSet, basename="shops")
router.register("categories", CategoryViewSet, basename="categories")
router.register("products", ProductViewSet, basename="products")
router.register("cart", CartViewSet, basename="cart")
router.register("cart-items", CartItemViewSet, basename="cart-items")
router.register("orders", OrderViewSet, basename="orders")
router.register("addresses", AddressViewSet, basename="addresses")

urlpatterns = [
    path("", include(router.urls)),
    path(
        "admin-dashboard/",
        AdminDashboardView.as_view(),
        name="admin-dashboard",
    ),
]
