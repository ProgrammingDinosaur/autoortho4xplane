"""Conservative camera tests and timing of X-Plane's four-frame scenery work."""
from pathlib import Path
import os
import shutil
import subprocess

import pytest


@pytest.fixture(scope="module")
def native(tmp_path_factory):
    cc = os.getenv("CC") or shutil.which("cc") or shutil.which("gcc")
    if not cc:
        pytest.skip("A C compiler is required for the native camera tests")
    root = Path(__file__).resolve().parents[1]/"photogrammetry"/"plugin"
    folder = tmp_path_factory.mktemp("front")
    binary = folder/("check.exe" if os.name == "nt" else "check")
    source = folder/"check.c"
    source.write_text(CHECKS, encoding="ascii")
    subprocess.run([cc, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-I", str(root),
                    "-I", str(Path(__file__).resolve().parent),
                    str(source), "-o", str(binary), "-lm"], check=True)
    return binary


@pytest.mark.parametrize("case", ["clock", "bounds", "lens", "near", "pose", "vertices", "footprint", "shadow"])
def test_protected_view(native, case):
    subprocess.run([native, case], check=True, timeout=10)


CHECKS = r"""
#include <math.h>
#include <stdio.h>
#include <string.h>
#include "front.h"
#include "front_test_bounds.h"

#define CHECK(q) do {if (!(q)) {fprintf(stderr, "line %d: %s\n", __LINE__, #q); return 1;}} while(0)
static int cycle(double frame, int gap) {
    FrontClock clock = {0};
    double now = 50.;
    int count = 0, first = -1, observed = 0, hit = 0;
    for (int i = 0; i < (int)(25./frame); ++i) {
        int due = front_due(&clock, now);
        if (now >= 51.+observed*10.005 && first < 0) first = i;
        int pos = i-first;
        int pass = first >= 0 && pos <= 3*gap && pos%gap==0;
        if (pass && observed >= 1 && due) ++hit;
        if (first >= 0 && pos == 3*gap) {observed++; first=-1;}
        if (due) ++count;
        now += pass ? (due ? .037 : .083) : frame;
    }
    CHECK(observed == 3 && hit == 8);
    CHECK(count <= 60);
    CHECK(!front_due(&clock, now+1.));
    for (int i=1; i<100; ++i) CHECK(!front_due(&clock, now+1.+i*frame));
    return 0;
}

static FrontBox item(double x, double y, double z, double ex, double ey, double ez) {
    FrontBox b = {{x,y,z},{ex,ey,ez}};
    return b;
}

int main(int argc, char **argv) {
    CHECK(argc == 2);
    FrontView view;
    if (!strcmp(argv[1],"shadow")) {
        FrontShadow sun;
        CHECK(front_view(&view, 0.,200.,0.,0.,-5.,0.,80.,1.,2560,1421,4.));
        FrontBox tower=item(0.,400.,1800.,60.,400.,60.);
        CHECK(front_outside(&view,&tower,0.,0.));
        /* Sun behind the aircraft. With low sun the tower shades the
           ground ahead, with high sun its entire shadow stays behind. */
        CHECK(front_sun(&sun,&view,180.,5.) && front_casts(&sun,&view,&tower));
        CHECK(front_sun(&sun,&view,180.,5.));
        /* Without an intersection height even a lawn behind the pilot
           would be treated as casting into the image. */
        FrontBox low=item(0.,5.,1800.,60.,5.,60.);
        CHECK(front_casts(&sun,&view,&low));
        front_ground(&sun,-30.);
        CHECK(!front_casts(&sun,&view,&low));
        CHECK(front_casts(&sun,&view,&tower));
        front_ground(&sun,-700.);
        CHECK(front_casts(&sun,&view,&low));
        CHECK(front_sun(&sun,&view,180.,65.) && !front_casts(&sun,&view,&tower));
        CHECK(front_sun(&sun,&view,0.,5.) && !front_casts(&sun,&view,&tower));
        CHECK(front_sun(&sun,&view,0.,-20.) && !front_casts(&sun,&view,&tower));
        CHECK(!front_sun(&sun,&view,1.,NAN));
        CHECK(!front_sun(&sun,&view,-999.,35.));
        tower=item(4500.,500.,-1000.,30.,500.,30.);
        CHECK(front_sun(&sun,&view,90.,5.) && front_casts(&sun,&view,&tower));
        CHECK(front_sun(&sun,&view,270.,5.) && !front_casts(&sun,&view,&tower));
        return 0;
    }
    if (!strcmp(argv[1],"footprint")) {
        FrontBox box;
        CHECK(front_cell(&box,16,19.43,0.,0.));
        CHECK(box.extent[0]>=297. && box.extent[2]>=315.);
        CHECK(box.center[1]-box.extent[1]<=-400 && box.center[1]+box.extent[1]>=1200);
        CHECK(front_cell(&box,14,0.,0.,0.) && box.extent[2]>=1240.);
        CHECK(front_cell(&box,17,51.,0.,0.) && box.extent[0]>=191.);
        CHECK(front_cell(&box,18,19.,0.,0.) && box.extent[2]>=77.);
        CHECK(front_cell(&box,20,44.,0.,0.) && box.extent[2]>=20.);
        CHECK(!front_cell(&box,13,0.,0.,0.) && !front_cell(&box,21,0.,0.,0.));
        CHECK(!front_cell(&box,16,NAN,0.,0.) && !front_cell(&box,16,90.,0.,0.));
        CHECK(!front_cell(&box,16,44.9999,0.,0.));
        CHECK(!front_cell(&box,15,-67.5,0.,0.));
        /* A house behind the pilot at low sun. Its shadow ends long before
           the picture, but only its real height can tell. */
        FrontShadow sun;
        FrontBox house;
        CHECK(front_view(&view,0.,300.,0.,0.,-10.,0.,80.,1.,2560,1421,8.));
        CHECK(front_sun(&sun,&view,180.,8.));
        front_ground(&sun,-100.);
        CHECK(front_cell(&box,18,19.,0.,0.));
        house=front_place(&box,0.,0.,4000.,0.,0.,0.);
        CHECK(front_casts(&sun,&view,&house));
        CHECK(front_cell(&box,18,19.,-2.,12.));
        CHECK(box.center[1]-box.extent[1]<=-2. && box.center[1]+box.extent[1]>=12.);
        house=front_place(&box,0.,0.,4000.,0.,0.,0.);
        CHECK(!front_casts(&sun,&view,&house));
        /* A mountain at the same place does reach it. */
        CHECK(front_cell(&box,18,19.,-2.,900.));
        house=front_place(&box,0.,0.,4000.,0.,0.,0.);
        CHECK(front_casts(&sun,&view,&house));
        return 0;
    }
    if (!strcmp(argv[1],"vertices")) {
        const char *obj="I\n800\nOBJ\n\nTEXTURE texture.dds\nPOINT_COUNTS 3 0 0 3\n"
                        "VT -3.000 0.500 12.000 0 0 1 .4 .1\n"
                        "VT 8.500 9.000 -5.100 0 0 1 .8 .3\n"
                        "VT 10.000 -2.750 14.300 0 0 1 .1 .5\nIDX 0\nIDX 1\nIDX 2\nTRIS 0 3\n";
        for (size_t chunk=1; chunk<128; ++chunk) {
            FrontScan scan={0};
            size_t n=strlen(obj);
            int done=0;
            for (size_t i=0; !done && i<n; i+=chunk)
                done=front_scan(&scan,obj+i,n-i<chunk ? n-i : chunk);
            CHECK(done==1);
            FrontBox local=front_result(&scan);
            CHECK(fabs(local.center[0]-3.5)<.001 && fabs(local.extent[0]-6.5)<.001);
            CHECK(fabs(local.center[1]-3.125)<.001 && fabs(local.extent[1]-5.875)<.001);
            CHECK(fabs(local.center[2]-4.6)<.001 && fabs(local.extent[2]-9.7)<.001);
            FrontBox placed=front_place(&local,100,200,300,90.,0.,0.);
            CHECK(fabs(placed.center[0]-95.4)<.001 && fabs(placed.center[2]-303.5)<.001);
            CHECK(placed.extent[0]>=9.7 && placed.extent[2]>=6.5);
        }
        const char *bad[]={"POINT_COUNTS 2 0 0 3\nVT 0 1 0 0 0 1 0 0\nIDX 0\n",
                           "POINT_COUNTS 1 0 0 3\nVT 0 nan 0 0 0 1 0 0\nIDX 0\n",
                           "POINT_COUNTS 1 0 0 3\nVT 0 1e3 0 0 0 1 0 0\nIDX 0\n",
                           "POINT_COUNTS 10000001 0 0 3\n",
                           "POINT_COUNTS 1 0 0 3\nVT -999999999999999999 1 2 0 0 1 0 0\nIDX 0\n"};
        for (unsigned i=0; i<sizeof bad/sizeof bad[0]; ++i) {
            FrontScan scan={0};
            CHECK(front_scan(&scan,bad[i],strlen(bad[i]))<0);
        }
        return 0;
    }
    if (!strcmp(argv[1],"clock")) {
        for (int gap = 8; gap <= 17; ++gap) {
            CHECK(!cycle(1./30., gap));
            CHECK(!cycle(1./60., gap));
            CHECK(!cycle(1./120., gap));
        }
        return 0;
    }
    CHECK(front_view(&view, 0.,0.,0., 0.,0.,0., 80.,1.,2560,1421,30.));
    FrontBox b;
    if (!strcmp(argv[1],"bounds")) {
        b=item(3400.,0.,-1000.,10.,20.,30.);
        CHECK(front_outside(&view,&b,0.,0.));
        b.extent[0]=800.;
        CHECK(!front_outside(&view,&b,0.,0.));
        b=item(0.,0.,3000.,50.,50.,50.);
        CHECK(front_outside(&view,&b,0.,0.));
        b.extent[2]=3300.;
        CHECK(!front_outside(&view,&b,0.,0.));
        b=item(0.,0.,3000.,0.,0.,0.);
        CHECK(!front_outside(&view,&b,0.,0.));
    } else if (!strcmp(argv[1],"lens")) {
        b=item(3000.,0.,-3000.,10.,20.,30.);
        CHECK(!front_outside(&view,&b,0.,0.));
        CHECK(front_view(&view, 0.,0.,0., 0.,0.,0.,80.,6.,2560,1421,30.));
        CHECK(front_outside(&view,&b,0.,0.));
        CHECK(!front_view(&view, 0.,0.,0., 0.,0.,0.,80.,0.,2560,1421,30.));
        CHECK(!front_view(&view, 0.,0.,0., 0.,0.,0.,80.,1.,0,1421,30.));
        CHECK(!front_view(&view, 0.,0.,0., 0.,NAN,0.,80.,1.,2560,1421,30.));
        CHECK(!front_view(&view, 0.,0.,0., 0.,0.,0.,155.,1.,2560,1421,30.));
    } else if (!strcmp(argv[1],"near")) {
        b=item(0.,-3000.,1800.,10.,20.,320.);
        CHECK(!front_outside(&view,&b,0.,0.));
        b=item(0.,0.,7500.,10.,20.,30.);
        CHECK(!front_outside(&view,&b,0.,7000.));
        CHECK(front_outside(&view,&b,0.,0.));
    } else if (!strcmp(argv[1],"pose")) {
        CHECK(front_view(&view, 20.,300.,10., 90.,-45.,0.,80.,1.,1920,1080,0.));
        b=item(3020.,-2700.,10.,5.,5.,5.);
        CHECK(!front_outside(&view,&b,0.,0.));
        b.center[1]=300.;
        CHECK(front_outside(&view,&b,0.,0.));
        CHECK(front_view(&view, 20.,300.,10., 90.,0.,90.,80.,1.,1920,1080,0.));
        b=item(3020.,2100.,10.,5.,5.,5.);
        CHECK(!front_outside(&view,&b,0.,0.));
        b=item(3020.,300.,1810.,5.,5.,5.);
        CHECK(front_outside(&view,&b,0.,0.));
    } else return 2;
    return 0;
}
"""
