from django.urls import path

from . import views

urlpatterns = [
    path("api/health/", views.health, name="health"),
    path("api/route-fuel/", views.route_fuel, name="route-fuel"),
    path("demo/", views.demo, name="demo"),
]
