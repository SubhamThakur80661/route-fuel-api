from django.urls import path
from django.views.generic import RedirectView

from . import views

urlpatterns = [
    path("", RedirectView.as_view(url="/demo/", permanent=False), name="root"),
    path("api/health/", views.health, name="health"),
    path("api/route-fuel/", views.route_fuel, name="route-fuel"),
    path("demo/", views.demo, name="demo"),
]
