# app/models/__init__.py
from .account import User, Profile, SSOAccount, Passkey, UserMFA
from .settings import UserSettings, NotificationSettings
from .products import Products, ProductsImage, ProductSizeVariant, ProductsSizeMeasurements, ProductsDiscount
from .orders import Order, OrderItem, WishlistItem
from .transactions import Transaction
from .category_tags import Category, Tag
from .blog import Blog, BlogImages
from .legislatives import Legislatives, LegislativeTenure
from .marketplace import (
    Vendor,
    Regulation,
    CategoryRegulation,
    VendorCompliance,
    BulkRequest,
    BulkRequestItem,
)
from .villages import Village, Culture, Landmark, ProminentPersons, NaturalResources, CurrentLeader

__all__ = [
    # Auth / account
    "User",
    "UserMFA",
    "Profile",
    "SSOAccount",
    "Passkey",
    # Settings
    "UserSettings",
    "NotificationSettings",
    # Catalogue
    "Category",
    "Tag",
    # Products
    "Products",
    "ProductsImage",
    "ProductSizeVariant",
    "ProductsSizeMeasurements",
    "ProductsDiscount",
    # Orders & transactions
    "Order",
    "OrderItem",
    "WishlistItem",
    "Transaction",
    # Blog
    "Blog",
    "BlogImages",
    # Legislatives
    "Legislatives",
    "LegislativeTenure",
    # Marketplace
    "Vendor",
    "Regulation",
    "CategoryRegulation",
    "VendorCompliance",
    "BulkRequest",
    "BulkRequestItem",
    # Villages
    "Village",
    "Culture", 
    "Landmark", 
    "ProminentPersons", 
    "NaturalResources", 
    "CurrentLeader",
]
