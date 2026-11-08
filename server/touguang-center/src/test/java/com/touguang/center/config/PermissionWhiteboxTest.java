package com.touguang.center.config;
import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;
import static org.mockito.ArgumentMatchers.*;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.touguang.center.dto.IdentityDtos.UserView;
import com.touguang.center.service.AuthService;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.mock.web.MockHttpServletResponse;
import org.springframework.web.method.HandlerMethod;

class PermissionWhiteboxTest {
    static class Endpoints {
        @PublicApi public void health() { }
        @RequirePermission("clients:read") public void clients() { }
        public void unclassified() { }
    }
    @Test void onlyExplicitPublicEndpointBypassesAuthentication() throws Exception {
        AuthService auth=mock(AuthService.class);var gate=new PermissionInterceptor(auth,new ObjectMapper());
        assertTrue(gate.preHandle(new MockHttpServletRequest(),new MockHttpServletResponse(),new HandlerMethod(new Endpoints(),"health")));
        verifyNoInteractions(auth);
    }
    @Test void unknownAndUnclassifiedEndpointsDenyByDefault() throws Exception {
        var gate=new PermissionInterceptor(mock(AuthService.class),new ObjectMapper());
        for(Object handler:List.of(new Object(),new HandlerMethod(new Endpoints(),"unclassified"))) {
            var response=new MockHttpServletResponse();
            assertFalse(gate.preHandle(new MockHttpServletRequest(),response,handler));assertEquals(403,response.getStatus());
        }
    }
    @Test void authenticatedUserStillRequiresPermission() throws Exception {
        AuthService auth=mock(AuthService.class);when(auth.authenticate(anyString(),any())).thenReturn(new UserView(7,"fixture","fixture",List.of("READ_ONLY"),List.of("roles:read")));
        var response=new MockHttpServletResponse();
        assertFalse(new PermissionInterceptor(auth,new ObjectMapper()).preHandle(new MockHttpServletRequest(),response,new HandlerMethod(new Endpoints(),"clients")));
        assertEquals(403,response.getStatus());
    }
    @Test void authorizedRequestCarriesUserContext() throws Exception {
        AuthService auth=mock(AuthService.class);var user=new UserView(7,"fixture","fixture",List.of("ADMIN"),List.of("clients:read"));
        when(auth.authenticate("fixture-token","fixture-machine")).thenReturn(user);
        var request=new MockHttpServletRequest();request.addHeader("Authorization","Bearer fixture-token");request.addHeader("X-Machine-Id","fixture-machine");
        assertTrue(new PermissionInterceptor(auth,new ObjectMapper()).preHandle(request,new MockHttpServletResponse(),new HandlerMethod(new Endpoints(),"clients")));
        assertSame(user,request.getAttribute(PermissionInterceptor.CURRENT_USER));
    }
}
